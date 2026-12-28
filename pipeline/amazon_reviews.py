"""
Reviews straight from Amazon's review pages.

Rainforest stopped returning reviews in November 2026, so they come from Amazon
itself, through the saved login in `amazon_cookies.<site>.txt`. The fetching and
parsing are `amazon_reviews_new.py`'s (repo root, imported untouched); this module
adds the three things the app needs on top of it:

  * A sample balanced across star ratings. Low-star reviews are where the
    product's problems are, and a plain "top reviews" page is mostly five stars,
    so reviews are taken ten at a time from 1 star up to 5 stars, round and round,
    until the cap is reached or every rating runs dry. The cap counts reviews as
    they will be stored (text present, no duplicate id or body), so a listing gets
    exactly the "Reviews per listing" setting whenever Amazon has that many.
  * Paging on Amazon's review page since December 2026 (`article.arp-review`).
    Page 1 of each rating is a plain request. Further pages exist only behind a
    JavaScript "Load more" button whose request Amazon refuses outside a real
    browser (HTTP 403), so those are read in a headless browser on the same
    login, started only when a rating has more than its first page holds.
  * No surprises. The script's own entry point opens a browser to sign in when
    the cookie has lapsed; here that is an exception the caller reports, and the
    sign-in window opens only when the user asks for it.
  * The app's review shape, so everything downstream reads these exactly like
    the reviews Rainforest used to send.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path

import amazon_reviews_new as scraper

import config
from pipeline import normalize

ROOT = Path(__file__).resolve().parent.parent

# Lowest first: when the cap cuts a round short, it is the high ratings that lose.
STARS = ("one_star", "two_star", "three_star", "four_star", "five_star")
STAR_VALUE = {name: i + 1 for i, name in enumerate(STARS)}

# A cap of 50 with one well-stocked rating needs 5 pages of it; this is a safety stop.
MAX_PAGES_PER_STAR = 12

# The new review page's review cards and its "Load more" button.
ARTICLE = "article.arp-review"
LOAD_MORE_ID = "arp-load-more-reviews"
LOAD_MORE = f'[data-testid="{LOAD_MORE_ID}"]'


class SignInNeeded(Exception):
    """No usable login for this site. Nothing more can be fetched until the user signs in."""


class RobotCheck(Exception):
    """Amazon answered with a robot check or a block. Stop, and try again later."""


class ReviewError(Exception):
    """This ASIN's reviews couldn't be read. Other ASINs may still work."""


class AccessLimited(Exception):
    """Amazon has limited review access on this account. Nothing more can be read until
    the account owner sends Amazon's verification request."""


# Shown in place of the review list once Amazon flags an account for "unusual activity".
# Every star filter then answers "No matching customer reviews" and pads the page with
# the same handful of top reviews, which must never be stored as a sample.
ACCESS_LIMITED = 'data-testid="arp-access-request"'


def access_limited_message(domain: str) -> str:
    return (f"Amazon has limited review access on the {domain} account after detecting "
            f"unusual activity, so reviews weren't fetched. Open {domain} in a browser signed "
            f"in to that account, open any product's reviews and send the verification "
            f"request Amazon offers. Once access is restored, press Fetch reviews.")


def site_tld(domain: str) -> str:
    """`amazon.ca` -> `ca`, `amazon.co.uk` -> `co.uk`."""
    return domain.split("amazon.", 1)[-1].strip(".").lower()


def cookies_path(domain: str) -> Path:
    return ROOT / f"amazon_cookies.{site_tld(domain)}.txt"


def signed_in(domain: str) -> bool:
    """Whether a login is saved for this site. It may still have expired."""
    return "=" in scraper.read_cookie_line(cookies_path(domain))


def sign_in_message(domain: str) -> str:
    return (f"Amazon sign-in for {domain} is missing or has expired, so reviews "
            f"weren't fetched. Sign in, then press Fetch reviews.")


class Session:
    """One signed-in connection to one Amazon site, shared by every ASIN in a run."""

    def __init__(self, domain: str):
        self.domain = domain
        self.tld = site_tld(domain)
        self.path = cookies_path(domain)
        cookies = scraper.read_cookie_line(self.path)
        if "=" not in cookies:
            raise SignInNeeded(sign_in_message(domain))
        self.client = scraper.DirectClient(cookies, self.tld, delay=config.AMAZON_DELAY,
                                           cookies_path=self.path)
        self.healthy = True
        self.browser = _Browser(self)

    @property
    def requests(self) -> int:
        return self.client.requests_made

    def close(self) -> None:
        self.browser.close()
        # Amazon refreshes the login as it is used; saving it back keeps it alive.
        # Not after a sign-in failure, which would save the signed-out state.
        if self.healthy:
            self.client.persist_cookies()


class BrowserUnavailable(Exception):
    """The headless browser couldn't start. Reviews stop at each rating's first page."""


class _Browser:
    """A headless browser for the "Load more" button, started the first time one is needed.

    One per Session, so one per job, and used only from the job's own thread, which
    Playwright's sync API requires. Edge first, as the colleague's script does, then
    Playwright's own Chromium. A failure to start is remembered and not retried.
    """

    def __init__(self, session: Session):
        self.session = session
        self._pw = self._browser = self._context = None
        self.error: str | None = None

    def open(self, url: str):
        """A new tab on `url`, signed in with the session's cookies."""
        if self.error:
            raise BrowserUnavailable(self.error)
        if self._context is None:
            self._start()
        page = self._context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        return page

    def _start(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.error = ("Playwright isn't installed. In the project's .venv run: "
                          "pip install playwright && playwright install chromium")
            raise BrowserUnavailable(self.error)
        problem = None
        try:
            self._pw = sync_playwright().start()
            for options in ({"channel": "msedge"}, {}):
                try:
                    self._browser = self._pw.chromium.launch(headless=True, **options)
                    break
                except Exception as exc:  # noqa: BLE001 - try the next browser
                    problem = exc
            if self._browser is None:
                raise problem
            self._context = self._browser.new_context()
            host = f"https://www.amazon.{self.session.tld}/"
            self._context.add_cookies([{"name": k, "value": v, "url": host} for k, v
                                       in self.session.client.session.cookies.get_dict().items()])
        except Exception as exc:  # noqa: BLE001 - reported once, reviews carry on
            self.error = f"the headless browser wouldn't start ({type(exc).__name__}: {str(exc)[:120]})"
            self.close()
            raise BrowserUnavailable(self.error)

    def close(self) -> None:
        for step in (lambda: self._browser and self._browser.close(),
                     lambda: self._pw and self._pw.stop()):
            try:
                step()
            except Exception:  # noqa: BLE001 - closing must never fail a fetch
                pass
        self._pw = self._browser = self._context = None


# The review page's own count for the current filter, e.g. "19 matching customer reviews".
# When the filter has none, the count element is left out, but the page's embedded state
# still says "No matching customer reviews" (and shows other ratings' reviews instead).
_ARP_COUNT = re.compile(r'class="arp-review-count"[^>]*>(?:\s*<[^>]+>)*\s*([0-9][0-9,.\s]*)')
_STATE_COUNT = re.compile(r'"reviewCountText"\s*:\s*"([^"]*)"')


def _matching_count(html: str, summary: dict) -> int | None:
    """How many written reviews the page says this filter has; None if it doesn't say."""
    match = _ARP_COUNT.search(html or "")
    if match:
        digits = re.sub(r"\D", "", match.group(1))
        return int(digits) if digits else None
    match = _STATE_COUNT.search(html or "")
    if match:
        text = match.group(1)
        if text.lower().startswith("no "):
            return 0
        digits = re.sub(r"\D", "", text.split(" ", 1)[0])
        if digits:
            return int(digits)
    return summary.get("public_review_count")   # the layout before December 2026


class _StarCursor:
    """Pages through one star rating's reviews, ten at a time."""

    def __init__(self, session: Session, asin: str, star: str, sort: str):
        self.session, self.asin, self.star, self.sort = session, asin, star, sort
        self.host = f"www.amazon.{session.tld}"
        self.page = 0
        self.token = None
        self.csrf = ""
        self.done = False
        self.error = None
        self.summary = {}
        self.matching = None   # how many reviews Amazon says this rating has, when it says
        self.read = 0          # rows of this rating read so far, before deduplication
        self.browse = False    # further pages come through the browser's "Load more"
        self.tab = None
        self.harvested = 0     # review cards in the tab already parsed
        self.first_url = (
            f"https://{self.host}/product-reviews/{asin}/?ie=UTF8&pageNumber=1"
            f"&filterByStar={star}&reviewerType=all_reviews&sortBy={sort}"
        )

    def _check(self, status: str) -> None:
        if status in (scraper.PageStatus.SIGNIN, scraper.PageStatus.BLOCKED):
            self.session.healthy = False
            raise SignInNeeded(sign_in_message(self.session.domain))
        if status == scraper.PageStatus.CAPTCHA:
            raise RobotCheck("Amazon asked for a robot check.")

    def _get(self, fn, *args, **kwargs) -> str:
        try:
            return fn(*args, **kwargs)
        except scraper.CookieError:
            # Amazon's "Verifying browser capabilities" wall, sometimes after a sign-in
            # redirect. Signing in through the browser window is what clears it.
            self.session.healthy = False
            raise SignInNeeded(sign_in_message(self.session.domain))
        except RuntimeError as exc:
            text = str(exc)
            if "404" in text:
                raise ReviewError(f"{self.asin} has no review page on {self.session.domain}.")
            if "403" in text or "405" in text:
                raise RobotCheck("Amazon blocked the request.")
            raise ReviewError(f"Amazon didn't answer for {self.asin} ({text[:120]}).")

    def _own_rating(self, rows: list[dict]) -> list[dict]:
        # A rating with no reviews of its own is padded with other ratings' reviews
        # under "No matching customer reviews". They aren't this rating's, so drop them.
        if self.matching == 0:
            return []
        want = STAR_VALUE[self.star]
        return [r for r in rows if r.get("stars") is None or int(r["stars"]) == want]

    def _check_tab(self) -> None:
        url = self.tab.url
        if "/ap/signin" in url or "/nojavascript" in url:
            self.session.healthy = False
            raise SignInNeeded(sign_in_message(self.session.domain))
        if "captcha" in url.lower() or \
                scraper.detect_status(self.tab.content()[:40000]) == scraper.PageStatus.CAPTCHA:
            raise RobotCheck("Amazon asked for a robot check.")

    def _close_tab(self) -> None:
        if self.tab is not None:
            try:
                self.tab.close()
            except Exception:  # noqa: BLE001
                pass
            self.tab = None

    def _browser_page(self) -> tuple[list[dict], bool]:
        """Click "Load more" once: the reviews it added, and whether more remain."""
        from playwright.sync_api import TimeoutError as BrowserTimeout

        if self.tab is None:
            self.tab = self.session.browser.open(self.first_url)
            try:
                self.tab.locator(ARTICLE).first.wait_for(timeout=20000)
            except BrowserTimeout:
                self._check_tab()
                raise
            # The tab shows page 1 again, which the plain request already read.
            self.harvested = min(self.tab.locator(ARTICLE).count(), self.read)

        articles, button = self.tab.locator(ARTICLE), self.tab.locator(LOAD_MORE)
        if not button.count():
            return [], False
        before = articles.count()
        self.tab.wait_for_timeout(int(1000 * max(config.AMAZON_DELAY, 1)))
        button.first.click(timeout=10000)
        try:
            articles.nth(before).wait_for(state="attached", timeout=15000)
        except BrowserTimeout:
            self._check_tab()
            return [], False
        self.tab.wait_for_timeout(600)   # let the rest of the batch attach
        html = articles.evaluate_all(
            "(els, n) => els.slice(n).map(e => e.outerHTML).join('')", self.harvested)
        self.harvested = articles.count()
        rows = scraper.parse_reviews_page(html, self.host)["reviews"]
        return rows, bool(button.count())

    def next_page(self) -> list[dict]:
        """The next ten or so reviews; an empty list once this rating is exhausted."""
        if self.done:
            return []
        self.page += 1

        if self.page == 1:
            html = self._get(self.session.client.get, self.first_url)
            if ACCESS_LIMITED in html:
                raise AccessLimited(access_limited_message(self.session.domain))
            result = scraper.parse_reviews_page(html, self.host)
            self._check(result["status"])
            if result["status"] == scraper.PageStatus.UNEXPECTED:
                raise ReviewError(f"Amazon's review page for {self.asin} wasn't recognisable.")
            rows = result["reviews"]
            self.summary = {k: v for k, v in (result.get("summary") or {}).items() if v}
            self.matching = _matching_count(html, self.summary)
            self.csrf = result["csrf"]
            self.token = (result["next_state"] or {}).get("nextPageToken")
            rows = self._own_rating(rows)
            self.read += len(rows)
            self.browse = (not self.token and LOAD_MORE_ID in html
                           and (self.matching or 0) > self.read)
            more = bool(self.token) or self.browse
        elif self.browse:
            try:
                rows, more = self._browser_page()
            except (SignInNeeded, RobotCheck):
                self._close_tab()
                raise
            except BrowserUnavailable as exc:
                rows, more, self.error = [], False, str(exc)
            except Exception as exc:  # noqa: BLE001 - this rating stops, the rest carry on
                rows, more = [], False
                self.error = f"Load more failed on page {self.page} ({type(exc).__name__})"
            rows = self._own_rating(rows)
            self.read += len(rows)
        else:
            data = {
                "asin": self.asin, "pageNumber": str(self.page), "nextPageToken": self.token,
                "filterByStar": self.star, "reviewerType": "all_reviews", "sortBy": self.sort,
                "formatType": "", "filterByKeyword": "", "filterByLanguage": "",
                "mediaType": "all_contents", "csrf": self.csrf,
            }
            headers = {"Referer": self.first_url, "Origin": f"https://{self.host}",
                       "anti-csrftoken-a2z": self.csrf}
            body = self._get(self.session.client.post_form,
                             f"https://{self.host}{scraper.AJAX_REVIEWS_PATH}",
                             data=data, headers=headers)
            self._check(scraper.detect_status(body))
            result = scraper.parse_ajax_body(body, self.host)
            if not result["recognized"]:
                raise ReviewError(f"Amazon's next page of reviews for {self.asin} wasn't recognisable.")
            rows = self._own_rating(result["rows"])
            self.read += len(rows)
            previous, self.token = self.token, result["token"]
            if self.token == previous:
                self.token = None
            more = bool(self.token)

        if (not rows or not more or self.page >= MAX_PAGES_PER_STAR
                or (self.matching is not None and self.read >= self.matching)):
            self.done = True
            self._close_tab()
        for row in rows:
            row.update({"filter": self.star, "page": self.page})
        return rows


def fetch_reviews(session: Session, asin: str, cap: int, sort: str | None = None) -> dict:
    """
    Up to `cap` reviews for one ASIN, balanced across star ratings.

    Exactly `cap` when Amazon has that many: a row counts only if it would be kept
    as a review (`to_review` gives it a body) and neither its id nor its text is
    already taken, the same rules `to_reviews` applies when it is stored.

    Raises SignInNeeded, RobotCheck or AccessLimited when nothing further can be
    fetched for any ASIN, and ReviewError when only this one failed outright. A rating that
    fails part-way is recorded and the others carry on.

    Returns the raw payload that is written to disk: the scraper's own rows
    under `reviews`, plus how each rating went.
    """
    sort = sort or config.AMAZON_REVIEW_SORT
    before = session.requests
    cursors = [_StarCursor(session, asin, star, sort) for star in STARS]
    rows: list[dict] = []
    seen: set[str] = set()
    bodies: set[str] = set()
    summary: dict = {}
    reached = 0

    while len(rows) < cap and any(not c.done for c in cursors):
        for cursor in cursors:
            if cursor.done or len(rows) >= cap:
                continue
            try:
                page = cursor.next_page()
                reached += 1
            except ReviewError as exc:
                # The first request failing means the ASIN itself is the problem.
                if not reached:
                    raise
                cursor.done, cursor.error = True, str(exc)
                continue
            summary = summary or cursor.summary
            for row in page:
                review = to_review(row)
                if not review or len(rows) >= cap:
                    continue
                key, body = scraper.review_identity(row), normalize.body_key(review["body"])
                if key in seen or body in bodies:
                    continue
                seen.add(key)
                bodies.add(body)
                rows.append(row)

    for cursor in cursors:      # the cap can stop a rating with its tab still open
        cursor._close_tab()

    # Amazon says there are reviews, yet none could be read: the page changed under the
    # parser. Fail the listing loudly rather than record it as fetched with no reviews.
    if not rows and any(c.matching for c in cursors):
        raise ReviewError(f"Amazon's review page for {asin} lists reviews the app couldn't "
                          f"read. The page layout may have changed.")

    return {
        "asin": asin,
        "domain": session.domain,
        "sort": sort,
        "cap": cap,
        "scraped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "requests": session.requests - before,
        "stars": [{"filter": c.star, "pages": c.page, "exhausted": c.done and not c.error,
                   "matching": c.matching,
                   "fetched": sum(1 for r in rows if r.get("filter") == c.star),
                   "error": c.error} for c in cursors],
        **summary,
        "review_count": len(rows),
        "reviews": rows,
    }


def to_review(row: dict) -> dict | None:
    """One scraped row in the app's review shape, or None if it has no usable text."""
    body = normalize.clean_text(row.get("review"))
    if len(body) < config.MIN_REVIEW_CHARS:
        return None
    stars = row.get("stars")
    if stars is None:
        stars = STAR_VALUE.get(row.get("filter"))
    elif float(stars).is_integer():
        stars = int(stars)
    return {
        "id": row.get("review_id") or None,
        "title": normalize.clean_text(row.get("title")),
        "body": body,
        "rating": stars,
        "date": normalize._parse_date(row.get("date") or ""),
        "verified_purchase": bool(row.get("verified_purchase")),
        "helpful_votes": row.get("helpful_votes") or 0,
        "source": "amazon",
    }


def to_reviews(payload: dict) -> list[dict]:
    """Every usable review in a raw payload, ids and bodies deduplicated."""
    reviews, ids, bodies = [], set(), set()
    for row in (payload or {}).get("reviews") or []:
        review = to_review(row)
        if not review:
            continue
        key = normalize.body_key(review["body"])
        if (review["id"] and review["id"] in ids) or key in bodies:
            continue
        if not review["id"]:
            review["id"] = f"amazon_{len(reviews) + 1}"
        ids.add(review["id"])
        bodies.add(key)
        reviews.append(review)
    return reviews


# One sign-in window at a time; a second click while it is open is refused.
_LOGIN_LOCK = threading.Lock()


def sign_in(domain: str, log=None, wait_seconds: int = 300) -> None:
    """Open a browser window on Amazon's sign-in page and save the login once it's done."""
    if not _LOGIN_LOCK.acquire(blocking=False):
        raise RuntimeError("A sign-in window is already open.")
    try:
        try:
            scraper.interactive_login(site_tld(domain), cookies_path(domain),
                                      log or (lambda *_: None), wait_seconds=wait_seconds)
        except SystemExit as exc:      # the script's way of saying playwright is missing
            raise RuntimeError(
                "The sign-in window needs Playwright. In the project's .venv run: "
                "pip install playwright && playwright install chromium") from exc
        if not signed_in(domain):
            raise RuntimeError(f"Sign-in to {domain} didn't complete.")
    finally:
        _LOGIN_LOCK.release()
