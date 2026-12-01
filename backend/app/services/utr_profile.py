"""Normalize the names and Chinese administrative regions used by UTR registration."""
import re
import unicodedata

from pypinyin import lazy_pinyin


SURNAME_READINGS = {
    "仇": "QIU", "区": "OU", "區": "OU", "单": "SHAN", "單": "SHAN",
    "解": "XIE", "查": "ZHA", "乐": "YUE", "樂": "YUE", "曾": "ZENG",
    "朴": "PIAO", "缪": "MIAO", "繆": "MIAO", "盖": "GE", "蓋": "GE",
    "万俟": "MOQI", "萬俟": "MOQI",
    "尉迟": "YUCHI", "尉遲": "YUCHI",
}
CITY_SPELLINGS = {
    "北京": "BEIJING", "上海": "SHANGHAI", "重庆": "CHONGQING",
    "西安": "XI'AN", "延安": "YAN'AN", "广安": "GUANG'AN",
    "香港": "HONG KONG", "澳门": "MACAO", "台北": "TAIPEI",
    "高雄": "KAOHSIUNG", "台中": "TAICHUNG", "台南": "TAINAN",
    "呼和浩特": "HOHHOT", "乌鲁木齐": "URUMQI", "拉萨": "LHASA",
    "哈尔滨": "HARBIN", "齐齐哈尔": "QIQIHAR", "鄂尔多斯": "ORDOS",
    "吐鲁番": "TURPAN", "喀什": "KASHGAR", "和田": "HOTAN",
}
DIRECT_COUNTIES = {"省直辖县级行政区划", "自治区直辖县级行政区划", "直辖县级行政区划"}


def _upper_ascii(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).replace("’", "'").replace("‘", "'")
    text = "".join(lazy_pinyin(text, v_to_u=True)).replace("ü", "u").replace("Ü", "U")
    text = unicodedata.normalize("NFKD", text)
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).upper().split())


def normalize_name(value: str, *, surname: bool = False) -> str:
    text = unicodedata.normalize("NFKC", value).strip()
    result = (SURNAME_READINGS.get(text) if surname else None) or _upper_ascii(text)
    if len(result) > 50 or not re.fullmatch(r"[A-Z]+(?:[ '\-][A-Z]+)*", result):
        raise ValueError("请核对姓名拼音，使用英文字母、空格、连字符或撇号")
    return result


def normalize_region(region: list[str]) -> str:
    province, city, *district = [part.strip() for part in region]
    if province in {"香港特别行政区", "澳门特别行政区"}:
        city = province
    elif city in {"市辖区", "县"} and province.endswith("市"):
        city = province
    elif city in DIRECT_COUNTIES:
        if not district or not district[0]:
            raise ValueError("请选择省直辖的具体城市或县")
        city = district[0]
    if not re.fullmatch(r"[\u3400-\u9fff]+", city):
        raise ValueError("请用省市滚轮选择城市")
    city = re.sub(r"(特别行政区|自治州|地区|林区|市|盟|县)$", "", city)
    result = CITY_SPELLINGS.get(city) or _upper_ascii(city)
    if not re.fullmatch(r"[A-Z]+(?:[ '][A-Z]+)*", result):
        raise ValueError("该城市暂无法转换，请重新选择")
    return result
