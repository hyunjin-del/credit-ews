"""기업리스크 보고서의 뉴스·경제이슈 검색에 쓰는 '신뢰 매체' 목록입니다.

웹 검색은 이 도메인들(하위 도메인 포함, 예: chosun.com → biz.chosun.com)에서만 하도록 제한합니다.
목록을 바꾸고 싶으면 여기만 고치면 됩니다. (도메인만 적고 https:// 는 붙이지 않습니다)
"""
from urllib.parse import urlparse

# 도메인: (매체 이름, 구분)
TRUSTED_SOURCES = {
    # 통신사
    "yna.co.kr": ("연합뉴스", "통신사"),
    "newsis.com": ("뉴시스", "통신사"),
    "news1.kr": ("뉴스1", "통신사"),
    # 경제지
    "hankyung.com": ("한국경제", "경제지"),
    "mk.co.kr": ("매일경제", "경제지"),
    "sedaily.com": ("서울경제", "경제지"),
    "edaily.co.kr": ("이데일리", "경제지"),
    "mt.co.kr": ("머니투데이", "경제지"),
    "fnnews.com": ("파이낸셜뉴스", "경제지"),
    "asiae.co.kr": ("아시아경제", "경제지"),
    "heraldcorp.com": ("헤럴드경제", "경제지"),
    "etnews.com": ("전자신문", "경제지"),
    "thebell.co.kr": ("더벨", "경제지"),
    # 종합지(경제 섹션 포함)
    "chosun.com": ("조선일보·조선비즈", "종합지"),
    "joongang.co.kr": ("중앙일보", "종합지"),
    "donga.com": ("동아일보", "종합지"),
    "hani.co.kr": ("한겨레", "종합지"),
    "khan.co.kr": ("경향신문", "종합지"),
    "hankookilbo.com": ("한국일보", "종합지"),
    # 방송
    "kbs.co.kr": ("KBS", "방송"),
    "imbc.com": ("MBC", "방송"),
    "sbs.co.kr": ("SBS", "방송"),
    "ytn.co.kr": ("YTN", "방송"),
    # 공공기관·협회
    "korea.kr": ("정책브리핑", "공공기관"),
    "bok.or.kr": ("한국은행", "공공기관"),
    "fsc.go.kr": ("금융위원회", "공공기관"),
    "fss.or.kr": ("금융감독원", "공공기관"),
    "moef.go.kr": ("기획재정부", "공공기관"),
    "motie.go.kr": ("산업통상자원부", "공공기관"),
    "molit.go.kr": ("국토교통부", "공공기관"),
    "kdi.re.kr": ("한국개발연구원", "공공기관"),
    "kostat.go.kr": ("통계청", "공공기관"),
    "kita.net": ("한국무역협회", "협회"),
    # 신용평가사
    "nicerating.com": ("NICE신용평가", "신용평가사"),
    "kisrating.com": ("한국기업평가", "신용평가사"),
    "korearatings.com": ("한국신용평가", "신용평가사"),
    # 해외 통신·경제지
    "reuters.com": ("Reuters", "해외 통신사"),
    "bloomberg.com": ("Bloomberg", "해외 경제지"),
}


def allowed_domains() -> list[str]:
    return list(TRUSTED_SOURCES)


def source_for(url: str | None) -> tuple[str, str] | None:
    """URL이 신뢰 매체 목록에 있으면 (매체 이름, 구분), 없으면 None."""
    host = (urlparse(url or "").hostname or "").lower()
    for domain, info in TRUSTED_SOURCES.items():
        if host == domain or host.endswith("." + domain):
            return info
    return None
