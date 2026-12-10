"""
Steam Store, Catalog, Pricing, Deals, and Market Intelligence.
"""

import concurrent.futures
from datetime import date, datetime, timedelta
import difflib
import json
import math
import platform
from pprint import pprint
import re
import time
from time import sleep
from typing import Any, Dict, List, Optional, Set, Tuple
import urllib
import urllib.parse
from urllib.parse import unquote

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
import requests
from steam_web_api import Steam
import steamspypi
from thefuzz import fuzz

import core.settings as settings
import core.text_utils as text_utils
import core.vault as vault
import core.vibe_engine as vibe_engine
from core.ai_tools import clean_json_for_ai
from core.safe_tool import safe_tool
from core.vault import calculate_status
from core.web_tools import (
    get_hltb_data,
    get_steam_bypass,
    get_steam_bypass_with_referer,
    get_store_data,
)

max_tags = 10
steam_id = None
_wishlist_ids_cache = {"fetched_at": 0.0, "appids": set()}


def resolve_steam_id(username_or_id):
    """
    Resolves a Steam username, vanity URL, or ID into the mandatory 64-bit numeric SteamID.
    """

    global steam_id

    if steam_id:
        return steam_id

    steam = Steam(settings.STEAM_API_KEY)

    # Check if it's already a numeric ID
    if username_or_id and username_or_id.isdigit() and len(username_or_id) == 17:
        return username_or_id

    # Try resolving as a Vanity URL (The most common case)
    # This hits: https://api.steampowered.com/ISteamUser/ResolveVanityURL/v0001/
    try:
        user_data = steam.users.search_user(username_or_id)

        # search_user: {'player': {'steamid': '765...', ...}}
        if 'player' in user_data and 'steamid' in user_data['player']:
            return user_data['player']['steamid']

    except Exception as e:
        print(f"Error resolving Steam ID: {e}")

    return None


def get_steam_avatar(username_or_id):
    """
    Fetches the URL of the user's full-size Steam avatar.
    Handles both SteamIDs (digits) and Vanity URLs (names).
    """
    global steam_id

    if not steam_id:
        steam_id = resolve_steam_id(settings.STEAM_USER)

    # Resolve Vanity URL if input is not digits (e.g., "maocide")
    if steam_id:
        resolve_url = "https://api.steampowered.com/ISteamUser/ResolveVanityURL/v0001/"
        params = {'key': settings.STEAM_API_KEY, 'vanityurl': username_or_id}
        try:
            r = requests.get(resolve_url, params=params)
            data = r.json()
            if data['response']['success'] == 1:
                steam_id = data['response']['steamid']
            else:
                print(f"Error resolving vanity URL: {data}")
                return None  # Or return a default asset path
        except Exception as e:
            print(f"API Error: {e}")
            return None

    # Get Player Summary (contains the avatar)
    summary_url = "https://api.steampowered.com/ISteamUser/GetPlayerSummaries/v0002/"
    params = {'key': settings.STEAM_API_KEY, 'steamids': steam_id}

    try:
        r = requests.get(summary_url, params=params)
        data = r.json()
        players = data['response']['players']

        if players:
            # Returns the URL for the 184x184px image
            return players[0]['avatarfull']
    except Exception as e:
        print(f"API Error: {e}")

    return None


def get_wishlist_appids(force_refresh: bool = False) -> Set[int]:
    """Retrieve and cache the user's Steam Wishlist AppIDs for fast O(1) badge lookups."""
    global _wishlist_ids_cache, steam_id
    now = time.time()
    if not force_refresh and _wishlist_ids_cache["appids"] and (now - _wishlist_ids_cache["fetched_at"]) < 300:
        return _wishlist_ids_cache["appids"]

    try:
        if not steam_id:
            steam_id = resolve_steam_id(settings.STEAM_USER)
        if steam_id:
            steam = Steam(settings.STEAM_API_KEY)
            raw = steam.users.get_profile_wishlist(steam_id)
            if isinstance(raw, list):
                ids = {int(x["appid"]) for x in raw if isinstance(x, dict) and "appid" in x and str(x["appid"]).isdigit()}
                _wishlist_ids_cache["fetched_at"] = now
                _wishlist_ids_cache["appids"] = ids
                return ids
    except Exception as e:
        print(f"Warning: Failed to fetch wishlist appids: {e}")
    return _wishlist_ids_cache["appids"]


def is_game_wishlisted(appid: Any) -> bool:
    """Return True if the game is present on the user's Steam Wishlist."""
    if not appid or not str(appid).isdigit():
        return False
    return int(appid) in get_wishlist_appids()


@safe_tool
def search_steam_store(
    term: str = "",
    tags: Optional[List[str]] = None,
    specials_only: bool = False,
    sort_by: str = "relevance",
    ownership: str = "all",
    limit: int = 10,
):
    """
    Scrapes the Steam Search page for games matching keywords, genre/mechanic tags, and sales filters.
    - term: keyword/title query (optional if tags or specials_only are provided)
    - tags: genre/mechanic tags projected onto official Steam tag IDs via VibeEngine
    - specials_only: if True, returns only games currently discounted or on sale (&specials=1)
    - sort_by: 'relevance' (default), 'recent' (Released_DESC), 'reviews' (Reviews_DESC), 'lowest_price' (Price_ASC)
    - ownership: 'all' (default), 'unowned' (only unowned games), or 'owned'
    - limit: max results to return
    """
    query_parts = ["category1=998"]  # Games only (no DLC/soundtracks)

    clean_term = (term or "").strip()
    if clean_term:
        encoded_term = urllib.parse.quote(clean_term)
        query_parts.append(f"term={encoded_term}")

    # Resolve semantic tags to Steam tag IDs via VibeEngine
    if tags:
        vibe = vibe_engine.VibeEngine.get_instance()
        resolved_tags = vibe.resolve_steam_tag_ids(tags)
        tag_ids = [str(t["tagid"]) for t in resolved_tags if "tagid" in t]
        if tag_ids:
            query_parts.append(f"tags={','.join(tag_ids)}")

    if specials_only:
        query_parts.append("specials=1")

    sort_lower = (sort_by or "relevance").lower()
    if sort_lower in ("recent", "release_date", "new"):
        query_parts.append("sort_by=Released_DESC")
    elif sort_lower in ("reviews", "score", "rating"):
        query_parts.append("sort_by=Reviews_DESC")
    elif sort_lower in ("lowest_price", "price_asc", "price"):
        query_parts.append("sort_by=Price_ASC")

    url = f"https://store.steampowered.com/search/?{'&'.join(query_parts)}"

    headers, cookies = get_steam_bypass()
    response = requests.get(url, headers=headers, cookies=cookies, timeout=10)
    soup = BeautifulSoup(response.text, 'html.parser')

    results = []
    rows = soup.select('#search_resultsRows > a')
    wishlist_ids = get_wishlist_appids()

    for row in rows:
        title_el = row.select_one('.title')
        if not title_el:
            continue
        title = title_el.text.strip()

        # Extract AppID from URL
        href = row.get('href', '')
        appid_match = re.search(r'/app/(\d+)', href)
        appid = appid_match.group(1) if appid_match else "N/A"

        # Check ownership and wishlist status
        is_owned = False
        is_wishlisted = False
        if appid and appid.isdigit():
            aid = int(appid)
            is_owned = vault.is_game_owned(aid)
            is_wishlisted = aid in wishlist_ids

        # Filter by library ownership if requested
        if ownership == "unowned" and is_owned:
            continue
        if ownership == "owned" and not is_owned:
            continue

        # Extract Price & Discount (modern Steam markup uses .discount_block/.discount_final_price)
        price = "N/A"
        discount = "None"
        pct_el = row.select_one('.discount_pct')
        if pct_el:
            discount = pct_el.text.strip() or "None"

        final_el = row.select_one('.discount_final_price')
        if final_el:
            price = final_el.text.strip() or "N/A"
        else:
            discount_block = row.select_one('.discount_block')
            if discount_block:
                raw_txt = discount_block.text.strip()
                if "Free" in raw_txt:
                    price = "Free"
                elif raw_txt:
                    price = raw_txt
            else:
                price_div = row.select_one('.search_price')
                if price_div:
                    raw_price = price_div.text.strip().split('$')
                    price = f"${raw_price[-1]}" if len(raw_price) > 1 else price_div.text.strip()

        if "free" in price.lower():
            price = "Free"

        # Extract Reviews
        review_span = row.select_one('.search_review_summary')
        reviews = "Unknown"
        if review_span:
            reviews = review_span.get('data-tooltip-html', '').split('<br>')[0]

        # Extract Release Date
        released_div = row.select_one('.search_released')
        release_date = released_div.text.strip() if released_div else "Unknown"

        results.append({
            "appid": appid,
            "name": title,
            "release_date": release_date,
            "price": price,
            "discount": discount,
            "reviews": reviews,
            "link": href,
            "owned": is_owned,
            "on_wishlist": is_wishlisted,
        })

        if len(results) >= limit:
            break

    return results


@safe_tool
def get_similar_games(game_name):
    """
    Calls steam api and steamspy to get recommended similar games and their details

    Args:
        :param game_name: the name of the game to search for
    Returns:
        :return: the game details and a max of 9 similar games details according to steam
    """
    # Get app info from api
    app = get_steam_app_info(game_name)
    if not app:
        return {"error": f"Game '{game_name}' not found on Steam."}

    target_appid = app["id"][0]

    headers, cookies = get_steam_bypass_with_referer(target_appid)
    # This URL is what the Steam Client uses to populate the "More Like This" section
    url = f"https://store.steampowered.com/recommended/morelike/app/{target_appid}/"
    response = requests.get(url, headers=headers, cookies=cookies, timeout=10)

    soup = BeautifulSoup(response.content, 'html.parser')

    # Target the specific grid container.
    # The main "Similar Items" list usually has the id="released" in this specific view.
    container = soup.find('div', id="released")

    if container:
        items = container.find_all('a', class_='similar_grid_capsule')[:9]
    else:
        items = soup.find_all('a', class_='similar_grid_capsule')[:9]

    if not items:
        return {"error": f"Could not extract 'More Like This' store capsules for '{game_name}'."}

    games_found = []

    for item in items:
        url = item.get('href')

        # Extract the title from the URL
        # URL format: https://store.steampowered.com/app/ID/GAME_NAME/?snr=...
        try:
            # Use urllib to robustly parse the URL path
            parsed = urllib.parse.urlparse(url)
            # path is usually /app/123/Name_Of_Game/
            path_segments = [s for s in parsed.path.split('/') if s]

            if len(path_segments) >= 3 and path_segments[0] == 'app':
                game_id = int(path_segments[1])
                game_slug = path_segments[2]
            else:
                continue

            # Clean up the name (remove underscores, decode URL characters)
            game_title = urllib.parse.unquote(game_slug).replace('_', ' ')

            games_found.append({
                "title": game_title,
                "appid": game_id,
                "url": url
            })
        except (IndexError, ValueError):
            continue

    print(f"Found {len(games_found)} games:")
    similar_games = []

    # Add target game first (Main Thread)
    similar_games.append(get_global_game_info(game_name, appid=target_appid))

    # Fetch similar games in parallel using ThreadPoolExecutor
    # Limiting to 4 workers to prevent overwhelming SteamSpy/Steam APIs
    # (Since get_global_game_info spawns its own threads, we keep this outer pool small)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        future_to_game = {
            executor.submit(get_global_game_info, game['title'], appid=game['appid']): game
            for game in games_found
        }

        for future in concurrent.futures.as_completed(future_to_game):
            game = future_to_game[future]
            print(f"- Fetched: {game['title']}")
            try:
                payload = future.result()
                similar_games.append(payload)
            except Exception as e:
                print(f"Error fetching details for {game['title']}: {e}")
                # Optional: Append error placeholder or skip

    return similar_games


@safe_tool
def get_game_deals(title, appid):
    def fetch_with_retry(url, params=None, retries=3, backoff_factor=1.0):
        for i in range(retries):
            try:
                response = curl_requests.get(url, params=params, impersonate="chrome120", timeout=10)
                if response.status_code == 429:
                    wait_time = backoff_factor * (2 ** i)
                    print(f"Rate limited (429). Retrying in {wait_time}s...")
                    sleep(wait_time)
                    continue
                response.raise_for_status()
                return response
            except Exception as e:
                wait_time = backoff_factor * (2 ** i)
                print(f"Request failed: {e}. Retrying in {wait_time}s...")
                sleep(wait_time)
                if i == retries - 1:
                    # Return None instead of raising to let safe_tool handle or return clean error
                    print(f"Max retries reached for {url}")
                    return None
        return None

    # Find the Game
    search_url = "https://www.cheapshark.com/api/1.0/games"
    search_params = {
        "title": title,
        "steamAppID": appid
    }

    print("Searching CheapShark for game...")
    response = fetch_with_retry(search_url, params=search_params)
    if not response:
        return {"error": "Failed to fetch deals after retries."}

    # Parse the JSON list
    games_list = response.json()

    if not games_list:
        print("No games found!")
        return {"error": "No deals found."}

    # The API returns a list, so we take the first item [0]
    first_match = games_list[0]

    # Extract the specific ID we need
    raw_deal_id = first_match['cheapestDealID']
    deal_id = unquote(raw_deal_id)
    game_name = first_match['external']

    print(f"   Found: {game_name}")
    print(f"   Deal ID: {deal_id}")

    # Use the ID for the Second Request
    deal_url = "https://www.cheapshark.com/api/1.0/deals"
    deal_params = {
        "id": deal_id
    }

    print("\nFetching CheapShark specific deal details...")
    deal_response = fetch_with_retry(deal_url, params=deal_params)
    if not deal_response:
        return {"error": "Failed to fetch specific deal details after retries."}

    deal_data = deal_response.json()

    # Print the final details
    print("\n--- Deal Details ---")
    print(f"Store ID: {deal_data['gameInfo']['storeID']}")
    print(f"Price: ${deal_data['gameInfo']['salePrice']}")
    print(f"Retail: ${deal_data['gameInfo']['retailPrice']}")

    store_url = "https://www.cheapshark.com/api/1.0/stores"
    store_params = {}

    store_response = fetch_with_retry(store_url)
    if not store_response:
        return {"error": "Failed to fetch stores list after retries."}

    store_data = store_response.json()
    store_name = ""
    for store in store_data:
        if store["storeID"] == deal_data['gameInfo']['storeID']:
            store_name = store["storeName"]
            break


    best_deal = {
        "store" : store_name,
        "price" : deal_data['gameInfo']['salePrice']
    }


    #print(best_deal)
    return best_deal


_REVIEW_FILTER_ENUM = {
    "all": 0,
    "summary": 0,
    "recent": 1,
    "updated": 2,
    "helpful": 0,
}

_REVIEW_TYPE_ENUM = {
    "all": 0,
    "positive": 1,
    "negative": 2,
}

_PURCHASE_TYPE_ENUM = {
    "steam": 0,
    "all": 1,
    "non_steam_purchase": 2,
}


@safe_tool
def get_reviews(appid, params=None):
    """
    Gets the reviews for a given appid from the Steam WebAPI.
    Uses the modern IUserReviewsService/GetAppReviews/v1/ endpoint and translates
    legacy string filter/review_type/purchase_type/language parameters into the
    protobuf int32 enums and repeated languages[0] format expected by Valve.

    Args:
        appid: The id of the app to get the reviews for.
        params: The parameters to be sent with the request.

    Returns:
        A dict containing the reviews and query_summary.
    """
    if params is None:
        params = {}

    url = 'https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/'
    clean_params = params.copy()
    clean_params['appid'] = str(appid)
    if settings.STEAM_API_KEY and 'key' not in clean_params:
        clean_params['key'] = settings.STEAM_API_KEY
    if 'cursor' not in clean_params:
        clean_params['cursor'] = '*'
    clean_params.pop('json', None)

    # Translate legacy string params to IUserReviewsService protobuf int32 enums
    if 'filter' in clean_params and isinstance(clean_params['filter'], str):
        clean_params['filter'] = _REVIEW_FILTER_ENUM.get(clean_params['filter'].lower(), 0)
    if 'review_type' in clean_params and isinstance(clean_params['review_type'], str):
        clean_params['review_type'] = _REVIEW_TYPE_ENUM.get(clean_params['review_type'].lower(), 0)
    if 'purchase_type' in clean_params and isinstance(clean_params['purchase_type'], str):
        clean_params['purchase_type'] = _PURCHASE_TYPE_ENUM.get(clean_params['purchase_type'].lower(), 1)
    elif 'purchase_type' not in clean_params:
        clean_params['purchase_type'] = 1  # Default to all purchases (Steam + non-Steam / F2P / free DLC)

    # Translate singular 'language' to repeated 'languages[0]' expected by IUserReviewsService
    if 'language' in clean_params:
        lang_val = clean_params.pop('language')
        if lang_val and 'languages[0]' not in clean_params:
            clean_params['languages[0]'] = str(lang_val)

    try:
        response = requests.get(url, params=clean_params, timeout=10)
        if response.status_code != 200:
            return {"success": 0, "reviews": [], "query_summary": {"num_reviews": 0}}
        data = response.json()
        resp_body = data.get('response', {})
        if resp_body:
            resp_body['success'] = 1
        return resp_body
    except Exception as e:
        print(f"Error fetching reviews for {appid}: {e}")
        return {"success": 0, "reviews": [], "query_summary": {"num_reviews": 0}}


@safe_tool
def get_reviews_summary(appid):
    """
    Gets the global review summary for a given appid via IUserReviewsService.

    Args:
        appid: The id of the app to get the review summary for.

    Returns:
        A dict containing the review summary (total_positive, total_negative, total_reviews, review_score_desc).
    """
    params = {
        'filter': 'all',
        'review_type': 'all',
        'purchase_type': 'all',
        'language': 'all',
        'num_per_page': 0,
    }

    response = get_reviews(str(appid), params)
    if isinstance(response, dict):
        return response.get('query_summary', {})
    return {}


_NON_GAME_QUERY_TOKENS = {
    "dlc", "soundtrack", "ost", "music", "artbook", "demo", "pack", "expansion", "pass", "bundle",
}


def _fetch_store_item_types(appids: List[int]) -> Dict[int, int]:
    """
    Batch-query Steam's IStoreBrowseService/GetItems/v1/ to retrieve the store item `type`
    (0 = Game, 4 = DLC, 11 = Soundtrack/Music) for candidate AppIDs in a single HTTP request.
    """
    if not appids:
        return {}
    payload = {
        "ids": [{"appid": aid} for aid in appids[:15]],
        "context": {"language": "english", "country_code": "US"},
        "data_request": {"include_basic_info": True},
    }
    try:
        resp = requests.get(
            "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
            params={"input_json": json.dumps(payload)},
            timeout=5,
        )
        if resp.status_code != 200:
            print(f"Warning: GetItems type lookup returned HTTP {resp.status_code}")
            return {}
        items = resp.json().get("response", {}).get("store_items", [])
        return {
            int(it["appid"]): it["type"]
            for it in items
            if it.get("appid") is not None and it.get("type") is not None
        }
    except Exception as e:
        print(f"Warning: GetItems type lookup failed: {e}")
        return {}


@safe_tool
def get_steam_app_info(game_name: str):
    """
    Fetches the app id for a given game name, using fuzzy logic and Steam item type
    disambiguation (preferring full games over DLC/soundtracks when no exact title match exists).
    """
    print(f"Hunting appid for '{game_name}'...")

    steam = Steam(settings.STEAM_API_KEY)

    # Strip trademark symbols & punctuation noise for Steam's suggest endpoint.
    search_term = text_utils.normalize_title(game_name, convert_roman=False) or game_name.strip()

    # Fetch list of candidates (Steam usually returns 5-20 results)
    results = steam.apps.search_games(search_term)

    if 'apps' not in results or not results['apps']:
        print(" -> Not found in the Steam void.\n")
        return None

    candidates = results['apps']
    target_norm = text_utils.normalize_title(game_name, convert_roman=True)

    print(f" -> Analyzing {len(candidates)} candidates...")

    # Pass 1: Normalized Exact Match always wins immediately (handles explicit DLC/OST lookups too)
    for app in candidates:
        title_norm = text_utils.normalize_title(app['name'], convert_roman=True)
        if title_norm and title_norm == target_norm:
            print(f" -> EXACT MATCH FOUND: {app['name']} ({app['id']})")
            return app

    # Pass 2: Batch-resolve store item types (0=Game, 4=DLC, 11=Soundtrack) for ambiguous multi-candidate queries
    item_types: Dict[int, int] = {}
    wants_non_game = bool(set(target_norm.split()) & _NON_GAME_QUERY_TOKENS)
    if len(candidates) > 1 and not wants_non_game:
        candidate_ids = [app['id'][0] for app in candidates if app.get('id') and isinstance(app['id'][0], int)]
        item_types = _fetch_store_item_types(candidate_ids)

    best_match = None
    best_adjusted = -1.0
    best_base_score = 0.0

    for app in candidates:
        title = app['name']
        aid = app['id'][0] if app.get('id') else None
        base_score = text_utils.score_title_match(game_name, title)
        adjusted = base_score
        itype = item_types.get(aid) if aid is not None else None

        if itype is not None:
            if itype == 0:
                if base_score >= 0.4:
                    adjusted += 0.25
            elif itype == 4:
                adjusted = max(0.0, adjusted - 0.10)
            else:
                adjusted = max(0.0, adjusted - 0.25)

        type_tag = f" | type={itype}" if itype is not None else ""
        print(f"    - Checking: '{title}' | Score: {base_score:.2f} -> {adjusted:.2f}{type_tag}")

        if adjusted > best_adjusted:
            best_adjusted = adjusted
            best_base_score = base_score
            best_match = app

    # Threshold Check: If even the best title match is weak, prefer Steam's top full game (or index 0)
    if best_base_score < 0.4:
        print(f" -> Best match score ({best_base_score:.2f}) is bad. Defaulting to Steam's top full-game pick.")
        if item_types:
            for app in candidates:
                aid = app['id'][0] if app.get('id') else None
                if item_types.get(aid) == 0:
                    return app
        return candidates[0]

    print(f" -> Winner: {best_match['name']} ({best_match['id']}) with score {best_adjusted:.2f}\n")
    return best_match


@safe_tool
def get_steam_app_discount(game_name:str):
    steam = Steam(settings.STEAM_API_KEY)

    app = steam.apps.search_games(game_name, fetch_discounts = True)
    if not app or not app.get("apps"):
        return {"error": f"Game '{game_name}' not found on Steam."}
    return app["apps"][0].get('discount')


@safe_tool
def get_steam_app_details(appid: int) -> Any:
    """
    Gets the app info for a given game name from the Steam API.

    Args:
        appid: The steam id of the game to get the app info for.

    Returns:
        A dictionary containing the app metadata.
    """
    try:
        store_url = f"https://store.steampowered.com/api/appdetails?appids={appid}&cc=US"
        headers, cookies = get_steam_bypass_with_referer(appid)
        response = requests.get(store_url, headers=headers, cookies=cookies, timeout=5)
        if response.status_code == 200:
            resp = response.json()
            if resp and str(appid) in resp and resp[str(appid)].get('success'):
                return resp[str(appid)].get('data')
    except Exception:
        pass

    try:
        steam = Steam(settings.STEAM_API_KEY)
        app = steam.apps.get_app_details(appid)
        return app[str(appid)].get('data')
    except Exception:
        return {}


@safe_tool
def get_steamspy_game_info(appid):
    """
    Gets the game info for a given appid from the SteamSpy API.

    Args:
        appid: The id of the app to get the game info for.

    Returns:
        A json object containing the game info.
    """
    data_request = dict()
    data_request['request'] = 'appdetails'
    data_request['appid'] = appid
    return steamspypi.download(data_request)


@safe_tool
def get_global_game_info(game_name, appid=None):
    """
    Retrieves comprehensive information about a game from various sources.

    This function aggregates data from Steam (app info, details, reviews summary),
    SteamSpy (game info, tags), and HowLongToBeat.com to provide a detailed
    payload for a given game. It handles cases where tags might not be available
    from SteamSpy by falling back to real-time tag scraping from the Steam store.
    It also calculates a user approval percentage based on positive and negative reviews.

    Args:
        game_name (str): The name of the game to retrieve information for.
        appid (int|str): Optional AppID to skip the search step.

    Returns:
        dict: A dictionary containing aggregated game information
    """

    # Must get the AppID first
    if appid is None:
        app_info = get_steam_app_info(game_name)
        if not app_info:
            return {"error": "Could not retrieve game information (appid)."}

        appid = app_info['id'][0]

    # Define the tasks we want to run in parallel
    tasks = {
        "details": (get_steam_app_details, appid),
        "spy": (get_steamspy_game_info, appid),
        "reviews": (get_reviews_summary, appid),
        "hltb": (get_hltb_data, game_name),
        "discount": (get_steam_app_discount, game_name),
        "deals": (get_game_deals, game_name, appid),
    }



    results = {}

    is_owned = vault.is_game_owned(appid)
    # Achievements not here
    # if is_owned:
    #     tasks["achievements"] = (get_achievement_stats, appid)
    # else:
    #     # Just return a placeholder so the Agent knows why it's missing
    #     results["achievements"] = "Game not owned."

    # Launch threads
    # max_workers=8 is usually plenty for network requests
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        # Submit all tasks
        future_to_key = {
            executor.submit(func, *args): key
            for key, (func, *args) in tasks.items()
        }

        # Wait for them to complete
        for future in concurrent.futures.as_completed(future_to_key):
            key = future_to_key[future]
            try:
                results[key] = future.result()
            except Exception as e:
                print(f"Task '{key}' failed: {e}")
                results[key] = None  # Handle failure gracefully

    # Unpack Results (Logic remains mostly the same, just reading from 'results' dict)
    app_details = results.get("details") or {}
    game_info = results.get("spy") or {}
    summary = results.get("reviews") or {}
    how_long_to_beat = results.get("hltb")
    discount = results.get("discount")
    best_deal = results.get("deals")
    #achievements = results.get("achievements")
    #steam_community = results.get("forums", "No forum data.")



    if how_long_to_beat and len(how_long_to_beat) > 0:
        best_match = max(how_long_to_beat, key=lambda x: x.similarity)
        how_long_to_beat_hours = {
            "main_story" : best_match.main_story,
            "main_extra" : best_match.main_extra,
            "completionist" : best_match.completionist
        }
        print(how_long_to_beat_hours)
    else:
        how_long_to_beat_hours = {}

    # Handle missing playtime data clearly for AI
    avg_forever_val = game_info.get('average_forever', 0)
    med_forever_val = game_info.get('median_forever', 0)

    playtime_avg_str = f"{round(avg_forever_val / 60, 1)} h" if avg_forever_val > 0 else "No Data"
    median_forever_str = f"{round(med_forever_val / 60, 1)} h" if med_forever_val > 0 else "No Data"

    all_tags = game_info.get('tags', {})
    # Sort by votes (high to low) and take the top 5
    if not all_tags is None and len(all_tags) > 0:
        top_tags = sorted(all_tags, key=all_tags.get, reverse=True)[:max_tags]
    else:
        top_tags = get_store_data(appid, max_tags)["tags"] # fallback to steam scraping to get tags

    approval = 0

    #print(app_details)

    positive = summary.get('total_positive')
    negative = summary.get('total_negative')
    # average_forever = round(game_info.get('average_forever') / 60, 1) # Moved up
    # median_forever = round(game_info.get('median_forever')/ 60, 1) # Moved up
    ccu = str(game_info.get('ccu')) if game_info.get('ccu') != 0 else "N/A" # For ai values of 0, implies missing.
    short_description = app_details.get('short_description', 'No description available.')

    def fmt_price(p):
        try:
            if p is None: return "N/A"
            val = int(p)
            if val == 0: return "N/A"
            return f"{val / 100:.2f}"
        except:
            return str(p)

    # Default price values
    price_data = {}
    final_formatted = fmt_price(game_info.get('price', "N/A"))
    initial_formatted = fmt_price(game_info.get('initialprice', 0))
    discount_percent = game_info.get('discount', 0)

    try:
        disc_val = int(discount_percent)
    except:
        disc_val = 0

    if disc_val > 0:
        price_str = f"{final_formatted} (MSRP: {initial_formatted} | -{discount_percent}% OFF)"
    else:
        price_str = final_formatted

    # Fallback to official Steam appdetails when SteamSpy lacks price or item is free
    if price_str == "N/A":
        if app_details.get("is_free"):
            price_str = "Free"
        else:
            po = app_details.get("price_overview")
            if isinstance(po, dict) and po.get("final_formatted"):
                po_disc = po.get("discount_percent") or 0
                if po_disc > 0 and po.get("initial_formatted"):
                    price_str = f"{po['final_formatted']} (MSRP: {po['initial_formatted']} | -{po_disc}% OFF)"
                else:
                    price_str = po["final_formatted"]

    total_reviews = None
    approval = 0.0
    if positive is not None and negative is not None and (positive + negative) != 0:
        total_reviews = positive + negative
        approval = round((positive / total_reviews) * 100, 1)

    # PRICE PER HOUR CALCULATION
    price_per_hour = "N/A (No Data)"
    price_per_hour_low = "N/A (No Data)"
    user_price_per_hour = "N/A (Not Owned)"

    try:
        # Get Main Story Hours
        main_hours = 0
        if how_long_to_beat and len(how_long_to_beat) > 0:
            main_hours = float(how_long_to_beat[0].main_story)

        if main_hours > 0:
            # Calculate for Official Steam Price
            # game_info['price'] is usually in Cents (e.g. 1999 for $19.99)
            steam_price_cents = game_info.get('price')
            if steam_price_cents is not None:
                steam_price = float(steam_price_cents) / 100.0
                pph = steam_price / main_hours
                price_per_hour = f"${pph:.2f}/h"

            # Calculate for Lowest Found Price (CheapShark)
            if best_deal and isinstance(best_deal, dict) and 'price' in best_deal:
                # best_deal['price'] is usually a string "14.99"
                deal_price = float(best_deal['price'])
                pph_low = deal_price / main_hours
                price_per_hour_low = f"${pph_low:.2f}/h"
        else:
            # Explicitly state why
            price_per_hour = "N/A (No HLTB Data)"
            price_per_hour_low = "N/A (No HLTB Data)"

        # User Cost Per Hour (Your Cost / Your Playtime)
        # Use Current Store Price as proxy for "Your Cost" since we don't have purchase history
        game_in_vault = vault.get_game_by_appid(appid)
        if game_in_vault:
             user_playtime_hrs = game_in_vault.get('playtime_forever', 0) / 60.0
             if user_playtime_hrs > 0.5: # Minimum 30 mins to avoid division by near-zero or massive numbers
                 current_price_cents = game_info.get('price', 0)
                 # Treat '0' as Free
                 if current_price_cents is not None:
                     current_price = float(current_price_cents) / 100.0
                     user_pph = current_price / user_playtime_hrs
                     user_price_per_hour = f"${user_pph:.2f}/h"
             else:
                 user_price_per_hour = "N/A (Low Playtime)"

    except Exception as e:
        print(f"Error calculating PPH: {e}")

    payload = {
        "title": game_info.get('name') or app_details.get('name') or game_name,
        "owned": is_owned,
        "description": short_description,
        "market_analysis": {
            "price_per_hour": price_per_hour,
            "price_per_hour_low": price_per_hour_low,
            "user_price_per_hour": user_price_per_hour,
            "official_current": price_str,
            "lowest_recorded": f"${best_deal.get('price')} ({best_deal.get('store')})" if isinstance(best_deal, dict) and 'price' in best_deal else "N/A"
        },
        "price": price_str,
        "discount": discount,
        "best_deal": best_deal,
        "developer": game_info.get('developer') or ", ".join(app_details.get('developers', [])) or "N/A",
        "publisher": game_info.get('publisher') or ", ".join(app_details.get('publishers', [])) or "N/A",
        "genre": game_info.get('genre') or ", ".join(g.get('description', '') for g in app_details.get('genres', [])) or "N/A",
        "total_positive": positive,
        "total_negative": negative,
        "total_reviews": total_reviews,
        "user_score": f"{approval}% Positive" if total_reviews else "N/A",  # Calculated approval
        "playtime_avg": playtime_avg_str,  # Tells AI if it's replayable
        "median_forever": median_forever_str,
        "how_long_to_beat_hours" : how_long_to_beat_hours, # Various values taken from how long to beat
        "ccu" : str(ccu) if ccu != 0 else "N/A",
        "tags": top_tags,  # The top tags sorted
        #"achievements": achievements,
        #"steam_community": steam_community
    }

    return payload


@safe_tool
def get_batch_game_details(game_names: list[str]) -> list:
    """
    Retrieves details for multiple games simultaneously.
    Use this when the user mentions multiple games to save time.

    Args:
        game_names: A list of strings, e.g. ["Hades", "Bastion", "Pyre"]

    Returns:
        List of game info payloads.
    """
    print(f"BATCH FETCHING {len(game_names)} GAMES")

    results = []

    # We use a ThreadPool to run the heavy get_global_game_info function
    # (which ALREADY uses threads, so we are nesting threads, but it's fine for I/O)
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        # Map the future to the game name so we know which result is which
        future_to_name = {
            executor.submit(get_global_game_info, name): name
            for name in game_names
        }

        for future in concurrent.futures.as_completed(future_to_name):
            name = future_to_name[future]
            try:
                data = future.result()
                # Ensure the name is present if not already (get_global_game_info usually adds 'title')
                if isinstance(data, dict) and "title" not in data:
                    data["title"] = name
                results.append(data)
            except Exception as e:
                print(f"Batch error for {name}: {e}")
                results.append({"title": name, "error": str(e)})

    return results


@safe_tool
def generate_contextual_dna(game_name, limit=10, status=None):
    """
    Hybrid Search: Combines Tag Intersection (Gameplay) + Vector Vibe (Atmosphere),
    with optional backlog `status` filtering (e.g. ['Unplayed']).
    """
    # Get Target Data
    target_payload = get_global_game_info(game_name)
    if not target_payload or "error" in target_payload:
        return {"error": f"Could not find data for {game_name}"}

    target_tags_list = target_payload.get('tags', [])
    target_tags_set = {t.lower() for t in target_tags_list}
    target_norm = text_utils.normalize_title(target_payload.get('name') or game_name)
    req_status = {s.lower() for s in status} if status else None

    # Prepare Vibe Query
    # We repeat the tags to scream at the AI that the GENRE matters
    tags_str = ", ".join(target_tags_list)
    desc = target_payload.get('description', '')
    vibe_query = f"{game_name}. {tags_str}. {tags_str}. {desc}"

    # Get All Games & Vibe Scores
    library = vault.get_all_games()
    library_ids = [g['appid'] for g in library]

    vibe = vibe_engine.VibeEngine.get_instance()
    # Auto-ingest if needed
    if not vibe.cache: vibe.ingest_library()

    # Get all vibe scores in one go
    vibe_map = vibe.get_batch_scores(vibe_query, library_ids)

    scored_games = []

    for game in library:
        if text_utils.normalize_title(game['name']) == target_norm or game['name'].lower() == game_name.lower():
            continue

        game_status = calculate_status(game)
        if req_status and game_status.lower() not in req_status:
            continue

        # SCORE A: TAG MATCH (Gameplay)
        game_tags = {t.strip().lower() for t in (game['tags'] or "").split(',') if t.strip()}
        if not game_tags:
            tag_score = 0
        else:
            # Jaccard Index: Intersection / Union
            intersection = len(target_tags_set.intersection(game_tags))
            union = len(target_tags_set.union(game_tags))
            tag_score = intersection / union if union > 0 else 0

        # SCORE B: VIBE MATCH (Atmosphere)
        vibe_score = vibe_map.get(game['appid'], 0)

        # 70% Mechanics, 30% Vibes
        final_score = (tag_score * 0.7) + (vibe_score * 0.3)

        # Filter trash matches
        if final_score > 0.25:
            scored_games.append({
                "game": game,
                "status": game_status,
                "score": final_score,
                "tag_overlap": len(target_tags_set.intersection(game_tags))
            })

    # Sort and Format
    scored_games.sort(key=lambda x: x['score'], reverse=True)

    results = []
    for item in scored_games[:limit]:
        g = item['game']
        results.append({
            "name": g['name'],
            "appid": g['appid'],
            "status": item['status'],
            "match_score": f"{int(item['score'] * 100)}%",
            "hltb_main_hours": f"{round(g['hltb_main'] / 60, 1)}h" if g.get('hltb_main') else "N/A",
            "hltb_completionist_hours": f"{round(g['hltb_completionist'] / 60, 1)}h" if g.get('hltb_completionist') else "N/A",
            "hours": f"{round(g.get('playtime_forever', 0) / 60, 1)}h",
            "tags": g.get('tags', '').split(',')[:5]
        })

    return results


# Re-exported from unified achievements engine for backwards compatibility
from core.game_intelligence.achievements import get_achievement_stats


@safe_tool
def get_user_wishlist(sort_by='recent', page=0, page_size=10):
    """
    Fetches the user's Steam Wishlist using a Hybrid API + Parallel Scrape method.
    Resolves the 'Redirect/Login' issue by using the official API for the list,
    and then fetching details only for the requested items.
    """

    global steam_id

    if not steam_id:
        steam_id = resolve_steam_id(settings.STEAM_USER)

    if not steam_id:
        return {"error": "Could not resolve Steam ID."}

    print(f"FETCHING WISHLIST FOR ID: {steam_id} (Page {page})")

    try:
        steam = Steam(settings.STEAM_API_KEY)

        # Get Raw List of AppIDs (Fast & Reliable)
        # Returns: [{'appid': 123, 'priority': 1, 'date_added': 12345}, ...]
        # This call bypasses the 'wishlistdata' URL redirect issue.
        raw_wishlist = steam.users.get_profile_wishlist(steam_id)

        # print(raw_wishlist)

        if not raw_wishlist:
            return {
                "error": "Wishlist is empty, or Steam Privacy Settings for 'Game details' are set to Private/Friends Only. Tell the user they must set 'Game details' to Public to use this feature."}

        # SORTING (Metadata Pre-Sort)
        if sort_by in ['cheapest', 'discount']:
            # If the wishlist is messy, 'recent' is the best baseline.
            # We want to find deals on games you actually remember adding first.
            raw_wishlist.sort(key=lambda x: x.get('date_added', 0), reverse=True)
        elif sort_by == 'priority':
            raw_wishlist.sort(key=lambda x: x.get('priority', 999))
        elif sort_by == 'recent':
            raw_wishlist.sort(key=lambda x: x.get('date_added', 0), reverse=True)

        # PAGINATION & SLICING
        is_price_sort = sort_by in ['cheapest', 'discount']

        # If looking for deals, we fetch a large 'chunk' (50) based on the current page.
        # This allows the Agent to say "Let me check the NEXT 50 games for deals..."
        chunk_size = 50 if is_price_sort else page_size

        start_idx = page * chunk_size
        end_idx = start_idx + chunk_size
        items_to_process = raw_wishlist[start_idx:end_idx]

        if not items_to_process:
            return []  # End of list reached

        # Define Worker for Parallel Fetching
        def fetch_details_worker(item):
            appid = item['appid']
            # Default structure
            res = {
                "name": f"AppID {appid}",
                "priority": item.get('priority', 999),
                "price": "N/A",
                "discount": 0,
                "appid": appid,
                "date_added": datetime.fromtimestamp(item.get('date_added', 0)).strftime("%Y-%m-%d %H:%M"),
            }
            # pprint(item)
            try:
                # Fetch details from Store API
                store_url = f"https://store.steampowered.com/api/appdetails?appids={appid}&cc=US"

                headers, cookies = get_steam_bypass_with_referer(appid)
                response = requests.get(store_url, headers=headers, cookies=cookies, timeout=5)

                # Check for the 429 Rate Limit Bomb
                if response.status_code == 429:
                    res['error'] = "RATE_LIMITED"
                    res['price'] = "Rate Limited"
                    return res

                resp = response.json()

                if resp and str(appid) in resp and resp[str(appid)]['success']:
                    data = resp[str(appid)]['data']
                    res['name'] = data.get('name', res['name'])

                    if data.get('is_free'):
                        res['price'] = "Free"
                    else:
                        price_data = data.get('price_overview')
                        if price_data:
                            res['price'] = price_data.get('final_formatted', 'N/A')
                            res['discount'] = price_data.get('discount_percent', 0)

            except Exception as e:
                res['error'] = str(e)
                res['price'] = "Error"

            return res

        # Execute Parallel Fetch
        enriched_results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            enriched_results = list(executor.map(fetch_details_worker, items_to_process))

        # POST-FETCH SORTING & TRIMMING
        if is_price_sort:
            def get_price_float(item):
                p = item.get('price', 'N/A')
                if p == 'Free': return 0.0
                if p == 'N/A' or p == 'Error': return 9999.0
                # Remove currency symbols safely
                clean = ''.join(c for c in str(p) if c.isdigit() or c == '.')
                try:
                    return float(clean)
                except ValueError:
                    return 9999.0

            if sort_by == 'cheapest':
                enriched_results.sort(key=get_price_float)
            elif sort_by == 'discount':
                enriched_results.sort(key=lambda x: x['discount'], reverse=True)

            # We fetched 50, sorted them by best deal, now return the top 10 of THIS chunk
            enriched_results = enriched_results[:page_size]

        return enriched_results

    except Exception as e:
        print(f"Wishlist Logic Error: {e}")
        return {"error": f"Error: {e}"}


@safe_tool
def get_steam_store_trends(category="specials"):
    """
    Fetches the current front-page trends directly from the Steam Store.
    Valid categories:
    - 'popular_new': Curated Popular New Releases / New & Trending via /explore/new/ (best for notable new drops).
    - 'new_releases': Chronological New Releases tab (raw latest drops from today, unfiltered).
    - 'specials': Featured current sales and major discounts.
    - 'top_sellers': Global Steam top sellers right now.
    - 'coming_soon': Popular upcoming Steam releases.
    """
    valid_categories = ['specials', 'top_sellers', 'popular_new', 'new_releases', 'coming_soon']

    # Auto-correct if the LLM hallucinates a category
    if category not in valid_categories:
        category = 'specials'

    wishlist_ids = get_wishlist_appids()

    if category == 'popular_new':
        try:
            parsed = _fetch_explore_popular_new()
            if not parsed:
                return {"error": "No curated popular new releases found on Steam /explore/new/."}

            results = []
            for item in parsed[:25]:
                appid = item["appid"]
                discount = item.get("discount_pct", 0)
                results.append({
                    "appid": appid,
                    "name": item.get("name", "Unknown"),
                    "discount": f"{discount}% OFF" if discount > 0 else "None",
                    "price": item.get("price", "TBA"),
                    "original": item.get("original_price", "N/A"),
                    "owned": vault.is_game_owned(appid),
                    "on_wishlist": appid in wishlist_ids,
                })

            return {
                "current_view": "popular_new",
                "total_items": len(results),
                "games": results,
            }
        except Exception as e:
            return {"error": f"Could not fetch Steam curated popular new releases: {e}"}

    url = "https://store.steampowered.com/api/featuredcategories/?cc=US"
    try:
        response = requests.get(url, timeout=5)
        response.raise_for_status()
        data = response.json()

        items_raw = data.get(category, {}).get('items', [])

        if not items_raw:
            return {"error": f"No data found for category: {category}"}

        results = []
        # Limit to 25 to keep the LLM context window clean and focused
        for item in items_raw[:25]:
            original_price = (item.get('original_price') or 0) / 100
            final_price = (item.get('final_price') or 0) / 100
            discount = item.get('discount_percent') or 0

            if final_price == 0 and category == 'coming_soon':
                price_str = "TBA"
            else:
                price_str = f"${final_price:.2f}" if final_price > 0 else "Free"

            appid = item.get('id', '')
            is_owned = False
            is_wishlisted = False
            if str(appid).isdigit():
                aid_int = int(appid)
                is_owned = vault.is_game_owned(aid_int)
                is_wishlisted = aid_int in wishlist_ids

            results.append({
                "appid": appid,
                "name": item.get('name', 'Unknown'),
                "discount": f"{discount}% OFF" if discount > 0 else "None",
                "price": price_str,
                "original": f"${original_price:.2f}" if original_price > 0 else "N/A",
                "owned": is_owned,
                "on_wishlist": is_wishlisted,
            })

        return {
            "current_view": category,
            "total_items": len(results),
            "games": results
        }

    except Exception as e:
        return {"error": f"Could not fetch Steam store trends: {e}"}


_GENERIC_STORE_TAGS: Set[str] = {
    'singleplayer', 'multiplayer', 'indie', 'early access', 'action', 'adventure',
    'casual', 'simulation', 'strategy', 'rpg', 'co-op', 'online co-op',
    'first-person', 'third person', 'pvp', '2d', '3d', 'story rich',
    'atmospheric', 'great soundtrack', 'vr', 'free to play', 'controller',
    'nudity', 'sexual content', 'anime', 'funny', 'difficult', 'relaxing',
    'physics', 'exploration', 'linear', 'open world', 'sandbox', 'replay value',
    'stylized', 'female protagonist', 'pixel graphics', 'competitive', 'esports'
}


_EARLY_ACCESS_TAG_ID = 493


def get_user_taste_profile(top_n_tags: int = 6) -> Tuple[List[Dict[str, Any]], Dict[int, str], Dict[int, float]]:
    """
    Computes normalized dynamic user taste scores:
    50% weight to 60-day recent playtime trends + 50% weight to lifetime baseline.
    Filters generic store fluff tags, maps to official Steam tag IDs via popular tags registry.
    Returns (top_tags_list, tag_id_to_name, tag_id_to_weight).
    """
    recent_tags = vault.get_all_tags(limit=100, recent_days=60)
    lifetime_tags = vault.get_all_tags(limit=100)

    recent_map = {r['name']: r['active_titles_count'] * 10 + r['lifetime_hours_in_tag'] for r in recent_tags}
    lifetime_map = {r['name']: r['lifetime_hours_in_tag'] for r in lifetime_tags}

    max_r = max(recent_map.values()) if recent_map else 0.0
    max_l = max(lifetime_map.values()) if lifetime_map else 0.0

    combined: Dict[str, float] = {}
    all_names = set(recent_map.keys()) | set(lifetime_map.keys())

    for name in all_names:
        if name.lower() in _GENERIC_STORE_TAGS:
            continue
        r_norm = (recent_map.get(name, 0.0) / max_r * 100.0) if max_r > 0 else 0.0
        l_norm = (lifetime_map.get(name, 0.0) / max_l * 100.0) if max_l > 0 else 0.0

        if max_r > 0 and max_l > 0:
            score = 0.50 * r_norm + 0.50 * l_norm
        elif max_l > 0:
            score = l_norm
        elif max_r > 0:
            score = r_norm
        else:
            score = 0.0

        if score > 0:
            combined[name] = round(score, 1)

    # Sort descending
    sorted_genres = sorted(combined.items(), key=lambda x: x[1], reverse=True)[:top_n_tags]

    # Map to Steam tag IDs using VibeEngine's popular tags catalog
    ve = vibe_engine.VibeEngine.get_instance()
    popular_tags = ve.get_steam_popular_tags()
    name_to_tid = {t['name'].lower(): t['tagid'] for t in popular_tags}
    id_to_name = {t['tagid']: t['name'] for t in popular_tags}

    tag_weights: Dict[int, float] = {}
    resolved_profile: List[Dict[str, Any]] = []

    for name, score in sorted_genres:
        tid = name_to_tid.get(name.lower())
        if not tid:
            match_res = ve.resolve_steam_tag_ids([name], threshold=0.7)
            if match_res:
                tid = match_res[0].get('tagid')
                id_to_name[tid] = match_res[0].get('name', name)
        if tid:
            tag_weights[tid] = score
            resolved_profile.append({
                "name": name,
                "tagid": tid,
                "score": score
            })

    return resolved_profile, id_to_name, tag_weights


def _parse_steam_release_date(raw_date: str, today: date) -> Tuple[Optional[str], Optional[str], Optional[int]]:
    """
    Parses Steam store release date string into (iso_date, weekday, days_diff).
    Handles '19 Nov, 2026', 'Nov 19, 2026', '19 Nov 2026', etc.
    """
    if not raw_date:
        return None, None, None

    cleaned = raw_date.strip()
    parsed_date: Optional[date] = None
    for fmt in ('%d %b, %Y', '%b %d, %Y', '%d %b %Y', '%d %B, %Y', '%B %d, %Y'):
        try:
            parsed_date = datetime.strptime(cleaned, fmt).date()
            break
        except ValueError:
            pass

    if parsed_date:
        days_diff = (parsed_date - today).days
        weekday = parsed_date.strftime('%A')
        return parsed_date.isoformat(), weekday, days_diff

    return None, None, None


def _parse_review_tooltip(tooltip: Optional[str]) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    """
    Parses Steam search review tooltip HTML like:
    'Positive<br>95% of the 24 user reviews for this game are positive.'
    Returns (sentiment_label, positive_pct, review_count).
    """
    if not tooltip:
        return None, None, None

    label = tooltip.split("<br>")[0].strip() if "<br>" in tooltip else None
    match = re.search(r"(\d+)%\s+of\s+the\s+([\d,]+)\s+user\s+reviews", tooltip)
    if match:
        pct = int(match.group(1))
        count = int(match.group(2).replace(",", ""))
        return label, pct, count
    return label, None, None


def _parse_explore_popular_new(html: str) -> List[Dict[str, Any]]:
    """
    Parses Steam's unauthenticated curated 'Popular New Releases' tab
    (#tab_newreleases_content) from https://store.steampowered.com/explore/new/.
    Returns lightweight dicts with appid, name, price, discount_pct, capsule_url, and tag_ids.
    """
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    pop_tab = soup.select_one("#tab_newreleases_content")
    if not pop_tab:
        return []

    results: List[Dict[str, Any]] = []
    for item in pop_tab.select("a.tab_item"):
        aid_raw = item.get("data-ds-appid")
        if not aid_raw or not aid_raw.isdigit():
            continue

        name_el = item.select_one(".tab_item_name")
        name = name_el.text.strip() if name_el else "Unknown Game"

        img_el = item.select_one("img.tab_item_cap_img")
        capsule_url = img_el.get("src", "") if img_el else ""

        disc_el = item.select_one(".discount_pct")
        discount_pct = 0
        if disc_el:
            txt = disc_el.text.strip().replace("-", "").replace("%", "")
            if txt.isdigit():
                discount_pct = int(txt)

        price_el = item.select_one(".discount_final_price")
        price_str = price_el.text.strip() if price_el else "TBA"

        orig_el = item.select_one(".discount_original_price")
        original_price_str = orig_el.text.strip() if orig_el else "N/A"

        tag_ids_raw = item.get("data-ds-tagids", "[]")
        try:
            tag_ids = json.loads(tag_ids_raw)
        except Exception:
            tag_ids = []

        results.append({
            "appid": int(aid_raw),
            "name": name,
            "price": price_str,
            "original_price": original_price_str,
            "discount_pct": discount_pct,
            "capsule_url": capsule_url,
            "tag_ids": tag_ids,
        })

    return results


_EXPLORE_NEW_URL = "https://store.steampowered.com/explore/new/"
_STEAM_STORE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "birthtime=283993201; mature_content=1",
}


def _fetch_explore_popular_new(timeout: int = 8) -> List[Dict[str, Any]]:
    """
    Single source of truth for fetching & parsing Steam's curated Popular New Releases
    (#tab_newreleases_content from https://store.steampowered.com/explore/new/).
    Used by both get_steam_store_trends(category='popular_new') and get_personalized_calendar().
    """
    response = requests.get(_EXPLORE_NEW_URL, headers=_STEAM_STORE_HEADERS, timeout=timeout)
    response.raise_for_status()
    return _parse_explore_popular_new(response.text)


@safe_tool
def get_personalized_calendar(
    days_ahead: int = 14,
    days_back: int = 30,
    top_taste_tags: int = 6,
) -> dict:
    """
    Personalized Release Calendar matching the Steam Store layout:
    - Horizon 1: Released in the Last 7 Days (card grid with discounts, prices, taste alignment)
    - Horizon 2: Released in the Last 30 Days (monthly highlights)
    - Horizon 3: Upcoming Week Schedule (Monday-Sunday day columns with today highlighted, plus next-week horizon)
    Scores and ranks drops against the user's recent and lifetime gaming taste profile, curated
    Steam Popular New Releases, review traction, and wishlist.
    """
    # 1. Taste Profile Forensics
    taste_profile, id_to_name, tag_weights = get_user_taste_profile(top_n_tags=top_taste_tags)

    # 2. Multi-Feed Query Orchestration
    search_urls: List[str] = [
        "https://store.steampowered.com/search/results/?category1=998&filter=popularcomingsoon&snr=1_7_7_230_7",
    ]

    # Add tag-specific streams for top 5 affinity tags
    for tag in taste_profile[:5]:
        tid = tag["tagid"]
        search_urls.append(f"https://store.steampowered.com/search/results/?category1=998&tags={tid}&sort_by=Released_DESC&snr=1_7_7_230_7")
        search_urls.append(f"https://store.steampowered.com/search/results/?category1=998&tags={tid}&filter=popularcomingsoon&snr=1_7_7_230_7")

    def _fetch_feed(url: str) -> str:
        try:
            r = requests.get(url, headers=_STEAM_STORE_HEADERS, timeout=8)
            if r.status_code == 200:
                return r.text
        except Exception as e:
            print(f"Warning: Calendar feed fetch failed for {url}: {e}")
        return ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        pop_future = executor.submit(_fetch_explore_popular_new)
        html_pages = list(executor.map(_fetch_feed, search_urls))
        try:
            popular_new_items = pop_future.result()
        except Exception as e:
            print(f"Warning: Calendar popular_new fetch failed: {e}")
            popular_new_items = []

    # 3. Parse and Deduplicate
    wishlist_ids = get_wishlist_appids()
    today = date.today()
    parsed_games: Dict[int, Dict[str, Any]] = {}

    for html in html_pages:
        if not html:
            continue
        soup = BeautifulSoup(html, "html.parser")
        for row in soup.select("a.search_result_row"):
            aid_raw = row.get("data-ds-appid")
            if not aid_raw or not aid_raw.isdigit():
                continue
            aid = int(aid_raw)
            if aid in parsed_games:
                continue

            title_el = row.select_one(".title")
            name = title_el.text.strip() if title_el else "Unknown Game"

            img_el = row.select_one(".search_capsule img")
            capsule_url = img_el.get("src", "") if img_el else ""

            rel_el = row.select_one(".search_released")
            raw_released = rel_el.text.strip() if rel_el else ""

            iso_date, weekday, days_diff = _parse_steam_release_date(raw_released, today)

            # Price & Discount parsing
            disc_el = row.select_one(".discount_pct")
            discount_pct = 0
            if disc_el:
                txt = disc_el.text.strip().replace("-", "").replace("%", "")
                if txt.isdigit():
                    discount_pct = int(txt)

            price_el = row.select_one(".discount_final_price") or row.select_one(".search_price")
            price_str = price_el.text.strip() if price_el else "TBA"

            # Tag alignment forensics
            tag_ids_raw = row.get("data-ds-tagids", "[]")
            try:
                row_tag_ids = json.loads(tag_ids_raw)
            except Exception:
                row_tag_ids = []

            is_early_access = _EARLY_ACCESS_TAG_ID in row_tag_ids

            matched_pairs = [
                (id_to_name[t], tag_weights[t])
                for t in row_tag_ids
                if t in id_to_name and t in tag_weights
            ]
            # Sort matched tags by descending user weight and apply diminishing returns
            # so tag-stuffed asset flips cannot leapfrog focused high-affinity titles.
            matched_pairs.sort(key=lambda x: x[1], reverse=True)
            matched_tags = [name_t for name_t, _ in matched_pairs]
            base_taste_score = sum(
                weight * (0.5 ** idx) for idx, (_, weight) in enumerate(matched_pairs)
            )

            # Community review traction (unrated day-1 drops stay neutral; positive traction gets boosted, bad reception demoted)
            rev_el = row.select_one(".search_review_summary")
            tooltip = rev_el.get("data-tooltip-html") if rev_el else None
            review_summary, review_pct, review_count = _parse_review_tooltip(tooltip)

            traction_modifier = 0.0
            if review_pct is not None and review_count is not None and review_count >= 10:
                # Smooth logarithmic confidence ramp so small sample sizes (10-25 reviews)
                # get a modest nod instead of matching 300+ review breakouts.
                confidence = min(1.0, max(0.0, (math.log10(review_count) - 1.0) / 1.5))
                if review_pct >= 70:
                    quality = (review_pct - 65.0) / 35.0
                    traction_modifier = round((5.0 + 55.0 * confidence) * quality, 1)
                elif review_pct < 50:
                    traction_modifier = -40.0
                elif review_pct < 65:
                    traction_modifier = -15.0

            is_wishlisted = aid in wishlist_ids
            is_owned = vault.is_game_owned(aid)

            # Final score: diminished taste + review traction + wishlist priority
            taste_score = base_taste_score + traction_modifier + (100.0 if is_wishlisted else 0.0)

            parsed_games[aid] = {
                "appid": aid,
                "name": name,
                "release_raw": raw_released,
                "date": iso_date,
                "weekday": weekday,
                "days_diff": days_diff,
                "price": price_str,
                "discount_pct": discount_pct,
                "capsule_url": capsule_url,
                "is_early_access": is_early_access,
                "is_popular_new": False,
                "review_summary": review_summary,
                "review_pct": review_pct,
                "review_count": review_count,
                "is_wishlisted": is_wishlisted,
                "is_owned": is_owned,
                "matched_tags": matched_tags,
                "taste_score": round(taste_score, 1),
            }

    # 3b. Cross-reference & enrich with Steam's curated Popular New Releases (/explore/new/)
    for pop_item in popular_new_items:
        aid = pop_item["appid"]
        if aid in parsed_games:
            parsed_games[aid]["is_popular_new"] = True
            parsed_games[aid]["taste_score"] = round(parsed_games[aid]["taste_score"] + 35.0, 1)
            continue

        row_tag_ids = pop_item["tag_ids"]
        matched_pairs = [
            (id_to_name[t], tag_weights[t])
            for t in row_tag_ids
            if t in id_to_name and t in tag_weights
        ]
        matched_pairs.sort(key=lambda x: x[1], reverse=True)
        matched_tags = [name_t for name_t, _ in matched_pairs]
        base_taste_score = sum(
            weight * (0.5 ** idx) for idx, (_, weight) in enumerate(matched_pairs)
        )
        is_wishlisted = aid in wishlist_ids
        if base_taste_score <= 0 and not is_wishlisted:
            continue

        is_early_access = _EARLY_ACCESS_TAG_ID in row_tag_ids
        is_owned = vault.is_game_owned(aid)
        taste_score = base_taste_score + 35.0 + (100.0 if is_wishlisted else 0.0)

        parsed_games[aid] = {
            "appid": aid,
            "name": pop_item["name"],
            "release_raw": "Popular New",
            "date": None,
            "weekday": None,
            "days_diff": -1,  # Eligible for Horizon 1 (Last 7 Days) without faking a Horizon 3 weekday
            "price": pop_item["price"],
            "discount_pct": pop_item["discount_pct"],
            "capsule_url": pop_item["capsule_url"],
            "is_early_access": is_early_access,
            "is_popular_new": True,
            "review_summary": None,
            "review_pct": None,
            "review_count": None,
            "is_wishlisted": is_wishlisted,
            "is_owned": is_owned,
            "matched_tags": matched_tags,
            "taste_score": round(taste_score, 1),
        }

    # 4. Partition into Three Horizons
    # Horizon 1: Last 7 Days (-7 <= days_diff <= 0)
    h1_games = [
        g for g in parsed_games.values()
        if g["days_diff"] is not None and -7 <= g["days_diff"] <= 0
    ]
    h1_games.sort(key=lambda x: (x["is_wishlisted"], x["taste_score"], x["discount_pct"]), reverse=True)
    h1_top = h1_games[:16]

    # Horizon 2: Last 30 Days (-30 <= days_diff < -7)
    h2_games = [
        g for g in parsed_games.values()
        if g["days_diff"] is not None and -30 <= g["days_diff"] < -7 and (g["taste_score"] > 0 or g["is_wishlisted"])
    ]
    h2_games.sort(key=lambda x: (x["is_wishlisted"], x["taste_score"]), reverse=True)
    h2_top = h2_games[:12]

    # Horizon 3: Current Week Schedule (Monday..Sunday) + Upcoming Horizon
    monday = today - timedelta(days=today.weekday())
    week_days: List[Dict[str, Any]] = []

    for i in range(7):
        current_day = monday + timedelta(days=i)
        iso_str = current_day.isoformat()
        day_name = current_day.strftime("%A")
        display_date = current_day.strftime("%B %d")

        day_games = [g for g in parsed_games.values() if g["date"] == iso_str]
        day_games.sort(key=lambda x: (x["is_wishlisted"], x["taste_score"]), reverse=True)

        week_days.append({
            "date": iso_str,
            "weekday": day_name,
            "display_date": display_date,
            "is_today": (current_day == today),
            "is_past": (current_day < today),
            "games": day_games[:8],
        })

    # Beyond current week (up to days_ahead)
    beyond_sunday = monday + timedelta(days=7)
    cutoff_future = today + timedelta(days=days_ahead)

    beyond_week_games = [
        g for g in parsed_games.values()
        if g["days_diff"] is not None and g["days_diff"] > 0 and (
            g["date"] and g["date"] >= beyond_sunday.isoformat() and g["date"] <= cutoff_future.isoformat()
        )
    ]
    beyond_week_games.sort(key=lambda x: (x["date"], -x["taste_score"]))

    return {
        "generated_at": datetime.now().isoformat(),
        "taste_profile": taste_profile,
        "horizon_1_last_7_days": h1_top,
        "horizon_2_last_30_days": h2_top,
        "horizon_3_upcoming_week": {
            "days": week_days,
            "beyond_week": beyond_week_games[:10],
        },
        "summary_counts": {
            "total_analyzed": len(parsed_games),
            "last_7_days_count": len(h1_games),
            "last_30_days_count": len(h2_games),
            "upcoming_week_count": sum(len(d["games"]) for d in week_days),
        },
    }
