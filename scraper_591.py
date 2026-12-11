"""
591 租屋網 API 客戶端
查詢新北市/台北市指定區域的租屋物件（獨立套房/整層住家、電梯/公寓、排除頂加）
  - 新北市：板橋/土城/中和/永和/新店/新莊/三重/鶯歌/三峽/樹林
      套房+電梯 ≤22000；整層住家+公寓/電梯 ≤36000
  - 台北市（全區）：套房+電梯 ≤24000
  - 台北市（全區）：整層住家+公寓/電梯 ≤39000
"""

import time
import logging
import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://rent.591.com.tw"
API_URL = "https://bff-house.591.com.tw/v3/web/rent/list"

# 共用預設值
_BASE_PARAMS = {
    "kind": "1,2",        # 1=整層住家, 2=獨立套房
    "shape": "1,2",       # 1=公寓, 2=電梯大樓
    "not_cover": 1,       # 排除頂樓加蓋
    "role": 1,            # 屋主自租（排除仲介/代理人）
    "order": "posttime",  # 依刊登時間排序
    "orderType": "desc",  # 最新優先
    "firstRow": 0,
}

REGION_NAMES = {1: "台北市", 3: "新北市"}
SHAPE_NAMES = {"1": "公寓", "2": "電梯大樓"}

# 新北市區域代碼：板橋26,土城39,中和38,永和37,新店34,新莊44,三重43,三峽40,樹林41,鶯歌42
NTPC_SECTIONS = "26,39,38,37,34,44,43,40,41,42"

# 各區域搜尋條件
SEARCH_CONFIGS = [
    {
        **_BASE_PARAMS,
        "regionid": 3,                      # 新北市
        "section": NTPC_SECTIONS,
        "kind": "2",                        # 獨立套房
        "shape": "2",                       # 電梯大樓
        "rentprice": "0,22000",             # 租金上限 22000
    },
    {
        **_BASE_PARAMS,
        "regionid": 3,                      # 新北市
        "section": NTPC_SECTIONS,
        "kind": "1",                        # 整層住家
        "shape": "1,2",                     # 公寓,電梯大樓
        "rentprice": "0,36000",             # 租金上限 36000
    },
    {
        **_BASE_PARAMS,
        "regionid": 1,                      # 台北市（全區）
        "kind": "2",                        # 獨立套房
        "shape": "2",                       # 電梯大樓
        "rentprice": "0,24000",             # 租金上限 24000
    },
    {
        **_BASE_PARAMS,
        "regionid": 1,                      # 台北市（全區）
        "kind": "1",                        # 整層住家
        "shape": "1,2",                     # 公寓,電梯大樓
        "rentprice": "0,39000",             # 租金上限 39000
    },
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Origin": BASE_URL,
    "Referer": f"{BASE_URL}/list?region=3",
}


def _init_session() -> requests.Session:
    """
    建立帶有有效 Cookie 與裝置識別標頭的 requests Session。
    先 GET 搜尋頁取得 T591_TOKEN cookie，再帶入 device/deviceid header。
    """
    session = requests.Session()
    session.headers.update(HEADERS)

    # GET 搜尋頁取得 T591_TOKEN cookie
    resp = session.get(f"{BASE_URL}/list?region=3", timeout=15)
    resp.raise_for_status()

    token = session.cookies.get("T591_TOKEN", "")
    if not token:
        logger.warning("無法取得 T591_TOKEN，API 請求可能失敗")

    session.headers.update({
        "device": "pc",
        "deviceid": token,
    })

    # 延遲避免被擋
    time.sleep(1)
    return session


def _parse_items(raw_list: list) -> list:
    """將 API 回傳的 items 轉換為標準格式，過濾不符條件的物件。"""
    EXCLUDE_KEYWORDS = {"雅房", "頂加", "頂樓加蓋"}
    listings = []
    for item in raw_list:
        post_id = str(item.get("id", ""))
        if not post_id:
            continue

        title = item.get("title", "")
        if any(kw in title for kw in EXCLUDE_KEYWORDS):
            continue

        # address 格式：「板橋區-民族路一段」，取區名部分
        address_full = item.get("address", "")
        parts = address_full.split("-", 1)
        section_name = parts[0] if parts else ""

        area_val = item.get("area", "")
        area_str = str(area_val) if area_val else ""

        # 從 tags 推導建築類型：有「有電梯」tag → 電梯大樓，否則 → 公寓
        tags = item.get("tags", [])
        shape_name = "電梯大樓" if "有電梯" in tags else "公寓"

        listings.append({
            "post_id": post_id,
            "title": title,
            "price": item.get("price", ""),
            "section_name": section_name,
            "address": address_full,
            "layout": item.get("layoutStr", ""),
            "area": area_str,
            "floor_info": item.get("floor_name", ""),
            "kind_name": item.get("kind_name", ""),
            "shape_name": shape_name,
            "detail_url": item.get("url", ""),
        })
    return listings


def fetch_listings(session: requests.Session) -> list:
    """
    依 SEARCH_CONFIGS 逐一呼叫 591 搜尋 API，合併回傳所有租屋物件清單。
    每筆包含: post_id, title, price, section_name, address,
             layout, area, floor_info, kind_name, shape_name, detail_url
    失敗的搜尋條件略過，不影響其他條件。
    """
    all_listings = []
    seen_in_run: set = set()  # 避免跨 config 重複 post_id

    for params in SEARCH_CONFIGS:
        region = params.get("regionid")
        # 依據 regionid 動態更新 Referer，避免 API 因 Referer 不符而忽略請求
        session.headers.update({"Referer": f"{BASE_URL}/list?region={region}"})
        try:
            resp = session.get(API_URL, params=params, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.error("591 API 請求失敗 (regionid=%s): %s", region, e)
            continue

        raw_list = data.get("data", {}).get("items", [])
        if not raw_list:
            logger.info("591 API 回傳 0 筆資料 (regionid=%s, status=%s)",
                        region, data.get("status"))
            continue

        region_name = REGION_NAMES.get(region, str(region))
        # API 不回傳建築類型；搜尋條件只限一種時直接採用，比「有電梯」tag 推測準確
        fixed_shape = SHAPE_NAMES.get(str(params.get("shape", "")))
        items = _parse_items(raw_list)
        for item in items:
            item["region_name"] = region_name
            if fixed_shape:
                item["shape_name"] = fixed_shape
        new_items = [i for i in items if i["post_id"] not in seen_in_run]
        seen_in_run.update(i["post_id"] for i in new_items)
        all_listings.extend(new_items)
        logger.info("591 API (regionid=%s) 取得 %d 筆物件", region, len(new_items))

        time.sleep(1)  # 各 config 間延遲，避免被擋

    logger.info("591 API 合計取得 %d 筆物件", len(all_listings))
    return all_listings


def get_new_listings(session: requests.Session, seen_ids: set) -> list:
    """
    呼叫 fetch_listings，過濾掉 seen_ids 中已存在的 post_id。
    回傳僅包含新物件的 list。
    """
    all_listings = fetch_listings(session)
    new_listings = [l for l in all_listings if l["post_id"] not in seen_ids]
    if new_listings:
        logger.info("發現 %d 筆新物件（共 %d 筆）", len(new_listings), len(all_listings))
    return new_listings
