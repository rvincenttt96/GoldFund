from __future__ import annotations

import base64
import io
import logging
import os
import random
import re
import time
from collections import Counter
from pathlib import Path
from typing import Optional

from PIL import Image, ImageFilter, ImageOps
from selenium import webdriver
from selenium.common.exceptions import StaleElementReferenceException, TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

try:
    import pytesseract
except ImportError:
    pytesseract = None

try:
    import easyocr
except ImportError:
    easyocr = None

try:
    import ddddocr
except ImportError:
    ddddocr = None


_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_NUM_RE = re.compile(r"[\d۰-۹٠-٩]+(?:[٬,]\d{3})*")
_OCR_READER = None
_DDDD_DEFAULT = None
_DDDD_BETA = None
CAPTCHA_DIGITS = 5
LOGIN_ATTEMPTS = 8
CAPTCHA_REFRESHES = 5
logger = logging.getLogger("wallex_gold.live.karamad")


def normalize_number(text: str) -> str:
    s = (text or "").translate(_DIGIT_MAP)
    for sep in ("٬", "،", ",", " ", "\u00a0"):
        s = s.replace(sep, "")
    return s.strip()


def parse_int(text: str) -> int | None:
    n = normalize_number(text)
    return int(n) if n.isdigit() else None


def wait_visible(driver, locator, timeout=20):
    return WebDriverWait(driver, timeout).until(EC.visibility_of_element_located(locator))


def wait_clickable(driver, locator, timeout=20):
    return WebDriverWait(driver, timeout).until(EC.element_to_be_clickable(locator))


def clear_field(element):
    driver = element.parent
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center'}); arguments[0].focus();",
        element,
    )
    driver.execute_script(
        """
        const el = arguments[0];
        el.value = '';
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        """,
        element,
    )
    try:
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.BACKSPACE)
    except Exception:
        pass


def human_type(element, text, min_delay=0.04, max_delay=0.10):
    for char in text:
        element.send_keys(char)
        time.sleep(random.uniform(min_delay, max_delay))


def digits_only(text: str) -> str:
    return re.sub(r"\D", "", (text or "").translate(_DIGIT_MAP))


def login_error_is_fatal(detail: str) -> bool:
    """Credential and lock errors will not heal by solving another captcha."""
    text = detail or ""
    markers = (
        "نام کاربری",
        "رمز عبور نامعتبر",
        "قفل",
        "مسدود",
    )
    return any(marker in text for marker in markers)


def choose_captcha_digits(candidates: list[str], *, length: int = CAPTCHA_DIGITS) -> str:
    """Pick a unique majority exact-length digit string from OCR candidates."""
    cleaned = [digits_only(item) for item in candidates]
    exact = [item for item in cleaned if len(item) == length]
    if not exact:
        return ""
    ranked = Counter(exact).most_common()
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return ""
    return ranked[0][0]


def decode_captcha_src(src: str) -> Optional[Image.Image]:
    raw = (src or "").strip()
    if "base64," not in raw:
        return None
    payload = raw.split("base64,", 1)[1].strip()
    try:
        data = base64.b64decode(payload)
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        logger.exception("captcha base64 decode failed")
        return None


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


def captcha_image_variants(img: Image.Image) -> list[Image.Image]:
    """Mild variants only. Hard thresholds destroy Karamad's noisy digits."""
    rgb = img.convert("RGB")
    gray = ImageOps.grayscale(rgb)
    return [
        rgb,
        gray,
        gray.filter(ImageFilter.MedianFilter(3)),
        rgb.resize((rgb.width * 2, rgb.height * 2), Image.Resampling.LANCZOS),
        ImageOps.autocontrast(gray),
    ]


def _dddd_models():
    global _DDDD_DEFAULT, _DDDD_BETA
    if ddddocr is None:
        return []
    models = []
    if _DDDD_DEFAULT is None:
        _DDDD_DEFAULT = ddddocr.DdddOcr(show_ad=False)
    models.append(_DDDD_DEFAULT)
    if _DDDD_BETA is None:
        try:
            _DDDD_BETA = ddddocr.DdddOcr(show_ad=False, beta=True)
        except Exception:
            logger.warning("ddddocr beta model unavailable")
            _DDDD_BETA = False
    if _DDDD_BETA:
        models.append(_DDDD_BETA)
    return models


def _tesseract_captcha(img: Image.Image) -> list[str]:
    if pytesseract is None:
        return []
    gray = ImageOps.grayscale(img.convert("RGB"))
    up = gray.resize((gray.width * 3, gray.height * 3), Image.Resampling.LANCZOS)
    reads = []
    for variant in (img, gray, up, ImageOps.autocontrast(up)):
        try:
            reads.append(
                pytesseract.image_to_string(
                    variant,
                    config="--psm 7 -c tessedit_char_whitelist=0123456789",
                )
                or ""
            )
        except Exception as exc:
            logger.warning("tesseract captcha ocr failed: %s", exc)
            break
    return reads


def ocr_captcha_image(img: Image.Image) -> str:
    candidates: list[str] = []
    models = []
    try:
        models = _dddd_models()
    except Exception:
        logger.exception("ddddocr init failed")
    if models:
        for variant in captcha_image_variants(img):
            payload = _png_bytes(variant)
            for model in models:
                try:
                    candidates.append(model.classification(payload) or "")
                except Exception:
                    logger.exception("ddddocr captcha ocr failed")
        chosen = choose_captcha_digits(candidates)
        if chosen:
            return chosen
    candidates.extend(_tesseract_captcha(img))
    reader = _get_ocr_reader()
    if reader is not None:
        try:
            result = reader.readtext(img, detail=0, allowlist="0123456789", paragraph=False)
            candidates.append("".join(result))
        except Exception:
            logger.exception("easyocr captcha ocr failed")
    return choose_captcha_digits(candidates)


def set_native_value(driver, element, value: str):
    driver.execute_script(
        """
        const el = arguments[0];
        const val = String(arguments[1]);
        el.scrollIntoView({block:'center'});
        el.focus();
        const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
        desc.set.call(el, '');
        el.dispatchEvent(new Event('input', {bubbles:true}));
        desc.set.call(el, val);
        el.dispatchEvent(new InputEvent('input', {bubbles:true, data: val, inputType:'insertText'}));
        el.dispatchEvent(new Event('change', {bubbles:true}));
        """,
        element,
        value,
    )


def _get_ocr_reader():
    global _OCR_READER
    if easyocr is None:
        return None
    if _OCR_READER is None:
        _OCR_READER = easyocr.Reader(["en"], gpu=False)
    return _OCR_READER


def _linux_chrome_options(*, user_data_dir: Path, headless: bool = False) -> Options:
    options = Options()
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(f"--user-data-dir={user_data_dir}")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    # Sahra WAF blocks HeadlessChrome / very new Chrome UAs from this VPS.
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    if headless:
        options.add_argument("--headless=new")
    chrome_bin = os.environ.get("CHROME_BIN") or os.environ.get("GOOGLE_CHROME_BIN")
    if not chrome_bin:
        for candidate in (
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ):
            if os.path.exists(candidate):
                chrome_bin = candidate
                break
    if chrome_bin:
        options.binary_location = chrome_bin
    return options


def _chromedriver_path() -> str | None:
    """Prefer a local chromedriver. Iranian VPS often cannot fetch Chrome for Testing (403)."""
    env = os.environ.get("CHROMEDRIVER") or os.environ.get("CHROMEDRIVER_PATH")
    candidates = [env] if env else []
    candidates.extend(
        [
            "/usr/local/bin/chromedriver",
            "/usr/bin/chromedriver",
            "/opt/wallex-gold/Gold-Fund/bin/chromedriver",
        ]
    )
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def setup_driver(*, user_data_dir: Path, headless: bool = False):
    options = _linux_chrome_options(user_data_dir=user_data_dir, headless=headless)
    driver_path = _chromedriver_path()
    if driver_path:
        return webdriver.Chrome(service=Service(driver_path), options=options)
    return webdriver.Chrome(options=options)


class KaramadClient:
    """Linux port of the Karamad UI driver. One long-lived Chrome session."""

    def __init__(
        self,
        *,
        username: str,
        password: str,
        login_url: str,
        dashboard_url: str,
        artifact_dir: Path,
        user_data_dir: Path,
        confirm_seconds: float = 2.0,
        headless: bool = False,
    ):
        self.username = username
        self.password = password
        self.login_url = login_url
        self.dashboard_url = dashboard_url
        self.artifact_dir = artifact_dir
        self.user_data_dir = user_data_dir
        self.confirm_seconds = confirm_seconds
        self.headless = headless
        self.driver = None
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.user_data_dir.mkdir(parents=True, exist_ok=True)

    def start(self) -> None:
        if self.driver is not None:
            return
        self.driver = setup_driver(
            user_data_dir=self.user_data_dir,
            headless=self.headless,
        )
        try:
            self.driver.set_page_load_timeout(25)
            self.driver.set_script_timeout(25)
        except Exception:
            logger.exception("Chrome command timeouts failed")
        self._stealth()

    def _stealth(self) -> None:
        driver = self.driver
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        try:
            driver.execute_cdp_cmd(
                "Network.setUserAgentOverride",
                {"userAgent": ua, "platform": "Windows"},
            )
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": (
                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                    )
                },
            )
        except Exception:
            logger.exception("Chrome stealth CDP failed")

    def close(self) -> None:
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                logger.exception("Chrome quit failed")
            self.driver = None

    def is_logged_in(self) -> bool:
        if self.driver is None:
            return False
        try:
            url = (self.driver.current_url or "").lower()
        except WebDriverException:
            return False
        if "/auth/login" in url:
            return False
        return "/dashboard" in url or "/premium" in url

    def ensure_dashboard(self) -> None:
        try:
            self.start()
            if self.is_logged_in():
                if "premium/stock" not in (self.driver.current_url or "").lower():
                    self.driver.get(self.dashboard_url)
                    wait_visible(self.driver, (By.CSS_SELECTOR, "app-premium-stock"), timeout=30)
                return
            if not self.login():
                raise RuntimeError("KARAMAD_LOGIN_FAILED")
            self.dismiss_modal()
            if "premium/stock" not in (self.driver.current_url or "").lower():
                self.driver.get(self.dashboard_url)
                wait_visible(self.driver, (By.CSS_SELECTOR, "app-premium-stock"), timeout=30)
        except Exception:
            self.close()
            raise

    def _fill_login_input(self, element, value: str) -> None:
        driver = self.driver
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center'}); arguments[0].focus();",
            element,
        )
        try:
            element.click()
        except Exception:
            pass
        clear_field(element)
        human_type(element, value)
        actual = element.get_attribute("value") or ""
        if actual != value:
            set_native_value(driver, element, value)
            actual = element.get_attribute("value") or ""
        if actual != value:
            raise RuntimeError(f"LOGIN_FIELD_MISMATCH expected_len={len(value)} actual_len={len(actual)}")

    def _captcha_image(self):
        captcha_img = wait_visible(
            self.driver, (By.CSS_SELECTOR, "app-login app-captcha img"), timeout=20
        )
        WebDriverWait(self.driver, 10).until(
            lambda d: "base64," in (
                d.find_element(By.CSS_SELECTOR, "app-login app-captcha img").get_attribute("src") or ""
            )
        )
        captcha_img = self.driver.find_element(By.CSS_SELECTOR, "app-login app-captcha img")
        src = captcha_img.get_attribute("src") or ""
        img = decode_captcha_src(src)
        raw_path = self.artifact_dir / "captcha.png"
        if img is None:
            captcha_img.screenshot(str(raw_path))
            img = Image.open(raw_path).convert("RGB")
        else:
            img.save(raw_path)
        return img, src

    def refresh_captcha(self) -> None:
        driver = self.driver
        try:
            old = ""
            imgs = driver.find_elements(By.CSS_SELECTOR, "app-login app-captcha img")
            if imgs:
                old = imgs[0].get_attribute("src") or ""
            btn = driver.find_element(
                By.CSS_SELECTOR, "app-login app-captcha .input-group-append"
            )
            driver.execute_script("arguments[0].click();", btn)
            if old:
                WebDriverWait(driver, 8).until(
                    lambda d: (
                        d.find_element(By.CSS_SELECTOR, "app-login app-captcha img").get_attribute("src")
                        or ""
                    )
                    != old
                )
            else:
                time.sleep(0.8)
        except Exception:
            logger.exception("captcha refresh click failed")

    def _captcha_control_valid(self) -> bool:
        try:
            host = self.driver.find_element(By.CSS_SELECTOR, "app-login app-captcha")
            classes = host.get_attribute("class") or ""
            value = self.driver.find_element(By.CSS_SELECTOR, "app-login input#captcha").get_attribute("value") or ""
            return "ng-valid" in classes and "ng-invalid" not in classes and len(digits_only(value)) == CAPTCHA_DIGITS
        except Exception:
            return False

    def _fill_captcha(self, captcha_text: str) -> None:
        captcha_input = wait_visible(self.driver, (By.CSS_SELECTOR, "app-login input#captcha"))
        self._fill_login_input(captcha_input, captcha_text)
        try:
            captcha_input.send_keys(Keys.TAB)
        except Exception:
            pass
        try:
            WebDriverWait(self.driver, 3).until(lambda d: self._captcha_control_valid())
        except TimeoutException:
            # Angular CVA sometimes misses the first keystroke burst; type again.
            self._fill_login_input(captcha_input, captcha_text)
            captcha_input.send_keys(Keys.TAB)
            WebDriverWait(self.driver, 3).until(lambda d: self._captcha_control_valid())

    def _solve_fresh_captcha(self) -> str:
        last = ""
        for refresh_i in range(CAPTCHA_REFRESHES):
            img, src = self._captcha_image()
            last = ocr_captcha_image(img)
            logger.info("Captcha digits=%s refresh=%s", last or "<empty>", refresh_i)
            if len(last) != CAPTCHA_DIGITS:
                self.refresh_captcha()
                continue
            _img, latest_src = self._captcha_image()
            if latest_src and src and latest_src != src:
                logger.info("Captcha image changed during OCR, reading the new one")
                continue
            return last
        raise RuntimeError(f"CAPTCHA_OCR_FAILED last={last or '<empty>'}")

    def _wait_login_outcome(self, timeout: float = 20.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.is_logged_in():
                return True
            note = self.read_notification(timeout=1)
            if note:
                logger.warning("Karamad login notification: %s", note)
                return False
            time.sleep(0.25)
        return self.is_logged_in()

    def _login_error_text(self) -> str:
        driver = self.driver
        chunks = []
        note = self.read_notification(timeout=2)
        if note:
            chunks.append(note)
        try:
            host = driver.find_element(By.CSS_SELECTOR, "app-login app-captcha")
            if "ng-invalid" in (host.get_attribute("class") or ""):
                chunks.append("CAPTCHA_INVALID")
        except Exception:
            pass
        try:
            body = driver.find_element(By.TAG_NAME, "body").text or ""
            for line in body.splitlines():
                line = line.strip()
                if any(word in line for word in ("اشتباه", "نامعتبر", "کد امنیتی", "خطا")):
                    chunks.append(line)
        except Exception:
            pass
        return " | ".join(dict.fromkeys(chunks))

    def _login_once(self) -> bool:
        driver = self.driver
        driver.get(self.login_url)
        time.sleep(random.uniform(1.2, 2.0))
        if self.is_logged_in():
            logger.info("Karamad session still valid, skip login form")
            return True
        username_field = wait_visible(
            driver, (By.CSS_SELECTOR, "app-login input[formcontrolname='username']"), timeout=15
        )
        self._fill_login_input(username_field, self.username)
        password_field = wait_visible(
            driver, (By.CSS_SELECTOR, "app-login lib-virtual-keyboard input")
        )
        self._fill_login_input(password_field, self.password)

        captcha_text = self._solve_fresh_captcha()
        self._fill_captcha(captcha_text)
        typed = (
            driver.find_element(By.CSS_SELECTOR, "app-login input#captcha").get_attribute("value") or ""
        )
        if digits_only(typed) != captcha_text:
            raise RuntimeError(f"CAPTCHA_FIELD_MISMATCH typed_len={len(typed)}")
        if not self._captcha_control_valid():
            raise RuntimeError("CAPTCHA_CONTROL_INVALID")

        button = wait_clickable(
            driver, (By.CSS_SELECTOR, "app-login form button[type='submit']")
        )
        driver.execute_script("arguments[0].click();", button)
        if self._wait_login_outcome():
            return True
        raise RuntimeError(self._login_error_text() or "LOGIN_REJECTED")

    def login(self) -> bool:
        self.start()
        last_error = ""
        for attempt in range(1, LOGIN_ATTEMPTS + 1):
            try:
                if self._login_once():
                    logger.info("Karamad login ok attempt=%s url=%s", attempt, self.driver.current_url)
                    return True
            except Exception as exc:
                last_error = str(exc)
                detail = ""
                try:
                    detail = self._login_error_text()
                except Exception:
                    pass
                logger.warning(
                    "Karamad login attempt %s/%s failed url=%s err=%s detail=%s",
                    attempt,
                    LOGIN_ATTEMPTS,
                    getattr(self.driver, "current_url", "?"),
                    last_error,
                    detail,
                )
                self.save_debug(f"login_failed_{attempt}")
                if login_error_is_fatal(f"{last_error} {detail}"):
                    logger.error("Karamad login stopped: broker rejected credentials")
                    return False
                try:
                    self.refresh_captcha()
                except Exception:
                    pass
                time.sleep(0.8)
        logger.error("Karamad login failed after %s attempts: %s", LOGIN_ATTEMPTS, last_error)
        self.save_debug("login_failed")
        return False

    def solve_captcha(self) -> str:
        img, _src = self._captcha_image()
        processed_path = self.artifact_dir / "captcha_processed.png"
        ImageOps.grayscale(img).save(processed_path)
        text = ocr_captcha_image(img)
        if len(text) != CAPTCHA_DIGITS:
            raise RuntimeError("CAPTCHA_OCR_FAILED")
        logger.info("Captcha digits=%s", text)
        return text

    def dismiss_modal(self):
        try:
            close_btn = wait_clickable(
                self.driver,
                (
                    By.XPATH,
                    "//div[contains(@class,'bg-danger') and contains(@class,'cursor-pointer')]"
                    "//app-svg-icon[@icon='img-ico-close']",
                ),
                timeout=5,
            )
            close_btn.click()
            time.sleep(1)
        except TimeoutException:
            pass

    def read_balances(self) -> dict[str, int]:
        el = wait_visible(self.driver, (By.CSS_SELECTOR, "app-account-balance-summary"), timeout=20)
        raw = el.text
        labels = [
            "قدرت خرید سهام",
            "قدرت خرید مشتقه",
            "مجموع بلوکه",
            "مانده نهایی",
            "پرتفوی لحظه",
        ]
        found: dict[str, int] = {}
        for label in labels:
            m = re.search(re.escape(label) + r"[^\d۰-۹\n]*\n?\s*([\d٬,]+)", raw)
            if m:
                value = parse_int(m.group(1))
                if value is not None:
                    found[label] = value
        return found

    def order_side_label(self, side: str) -> str:
        word = "خرید" if side == "buy" else "فروش"
        labels = []
        for b in self.driver.find_elements(
            By.XPATH, f"//app-dashboard-common-order-panel//button[contains(., '{word}')]"
        ):
            if b.is_displayed():
                labels.append((b.text or "").replace("\n", " ").strip())
        return " | ".join(labels)

    def select_symbol(self, symbol: str):
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                self._select_symbol_once(symbol)
                return
            except StaleElementReferenceException as exc:
                last_exc = exc
                logger.warning("select_symbol stale attempt=%s symbol=%s", attempt + 1, symbol)
                time.sleep(0.6)
        raise RuntimeError(f"select_symbol stale for {symbol}") from last_exc

    def _select_symbol_once(self, symbol: str):
        driver = self.driver
        try:
            driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        except Exception:
            pass
        time.sleep(0.4)
        box = wait_clickable(driver, (By.CSS_SELECTOR, "lib-search-inline-dashboard"), timeout=20)
        box.click()
        time.sleep(0.4)
        search_input = wait_visible(driver, (By.CSS_SELECTOR, "lib-search-inline-dashboard input"), timeout=10)
        clear_field(search_input)
        human_type(search_input, symbol)
        WebDriverWait(driver, 12).until(
            lambda d: d.find_elements(
                By.CSS_SELECTOR,
                "ngb-typeahead-window button, [id^='ngb-typeahead-'] button, ngb-typeahead-window [role='option']",
            )
            or d.find_elements(By.CSS_SELECTOR, "[id^='ngb-typeahead-']")
        )
        options = []
        for sel in (
            "ngb-typeahead-window button",
            "ngb-typeahead-window [role='option']",
            "[id^='ngb-typeahead-'] button",
            "[id^='ngb-typeahead-']",
        ):
            found = []
            for o in driver.find_elements(By.CSS_SELECTOR, sel):
                try:
                    if o.is_displayed():
                        found.append(o)
                except StaleElementReferenceException:
                    continue
            if found:
                options = found
                break
        texts = []
        for o in options:
            try:
                texts.append((o.text or "").strip())
            except StaleElementReferenceException:
                texts.append("")
        chosen = None
        chosen_text = ""
        for o in options:
            try:
                txt = (o.text or "").strip()
            except StaleElementReferenceException:
                continue
            if "\n" in txt:
                continue
            first = txt.split()[0] if txt else ""
            if first == symbol or txt.startswith(symbol + " ") or txt.startswith(symbol + "("):
                chosen = o
                chosen_text = txt
                break
        if chosen is None:
            raise RuntimeError("no exact option for %s: %s" % (symbol, texts))
        driver.execute_script("arguments[0].click();", chosen)

        def panel_ready(d):
            label = self.order_side_label("buy")
            return bool(label) and symbol in label

        try:
            WebDriverWait(driver, 20).until(panel_ready)
        except TimeoutException:
            raise RuntimeError(
                "order panel still: %s not %s" % (self.order_side_label("buy"), symbol)
            )
        logger.info("order panel ok symbol=%s clicked=%s", symbol, chosen_text)

    def read_threshold_prices(self) -> tuple[int, int]:
        body = ""
        try:
            body = self.driver.find_element(By.TAG_NAME, "body").text or ""
        except Exception:
            body = ""
        compact = re.sub(r"\s+", " ", body)
        m = re.search(
            r"آستانه قیمت[^\d۰-۹]{0,12}([\d٬,]+)[^\d۰-۹]{1,12}([\d٬,]+)",
            compact,
        )
        if m:
            a, b = parse_int(m.group(1)), parse_int(m.group(2))
            if a and b and min(a, b) >= 1000:
                high, low = max(a, b), min(a, b)
                logger.info("آستانه قیمت high=%s low=%s", high, low)
                return high, low
        el = wait_visible(self.driver, (By.CSS_SELECTOR, "lib-range-indicator"), timeout=15)
        raw = el.text.strip() or (el.get_attribute("textContent") or "")
        nums = [parse_int(m.group(0)) for m in _NUM_RE.finditer(raw)]
        nums = [n for n in nums if n is not None and n >= 1000]
        if len(nums) < 2:
            raise ValueError(f"آستانه خوانا نیست: {raw!r}")
        low, high = min(nums[0], nums[1]), max(nums[0], nums[1])
        logger.info("آستانه fallback high=%s low=%s raw=%r", high, low, raw[:80])
        return high, low

    def clamp_price(self, price: int) -> int:
        high, low = self.read_threshold_prices()
        clamped = price
        if price < low:
            clamped = low
        elif price > high:
            clamped = high
        if clamped != price:
            logger.warning("clamp_price %s -> %s (low=%s high=%s)", price, clamped, low, high)
        return clamped

    def fill_order_panel(self, price: int, quantity: int):
        driver = self.driver
        wait_visible(driver, (By.CSS_SELECTOR, "app-dashboard-common-order-panel"), timeout=15)
        inputs = [
            i for i in driver.find_elements(By.CSS_SELECTOR, "app-dashboard-common-order-panel input")
            if i.is_displayed()
        ]
        price_el = next(
            (
                i
                for i in inputs
                if (i.get_attribute("id") or "").lower() == "price"
                or (i.get_attribute("name") or "").lower() == "price"
            ),
            None,
        )
        qty_el = next(
            (
                i
                for i in inputs
                if i != price_el
                and (
                    (i.get_attribute("id") or "").lower() in {"quantity", "qty", "volume", "count"}
                    or (i.get_attribute("name") or "").lower() in {"quantity", "qty", "volume", "count"}
                )
            ),
            None,
        )
        if qty_el is None:
            qty_el = next((i for i in inputs if i != price_el), None)
        if price_el is None or qty_el is None or price_el == qty_el:
            raise RuntimeError(f"فیلد قیمت/تعداد جدا نشد n={len(inputs)}")

        price_s, qty_s = str(price), str(quantity)
        set_native_value(driver, price_el, price_s)
        time.sleep(0.3)
        set_native_value(driver, qty_el, qty_s)
        time.sleep(0.3)
        actual_price = normalize_number(price_el.get_attribute("value") or "")
        actual_qty = normalize_number(qty_el.get_attribute("value") or "")
        if actual_price != price_s or actual_qty != qty_s:
            raise RuntimeError(
                f"فرم جور نیست. انتظار {price_s}/{qty_s} | فرم {actual_price}/{actual_qty}"
            )

    def click_side(self, side: str, symbol: str, *, actually_click: bool) -> str:
        word = "خرید" if side == "buy" else "فروش"
        btn = wait_clickable(
            self.driver,
            (By.XPATH, f"//app-dashboard-common-order-panel//button[contains(., '{word}')]"),
            timeout=10,
        )
        label = (btn.text or "").replace("\n", " ").strip()
        if symbol not in label:
            raise RuntimeError(f"button {label} is not {symbol}")
        time.sleep(self.confirm_seconds)
        if not actually_click:
            logger.info("DRY_RUN skip click %s", label)
            return f"DRY_RUN:{label}"
        self.driver.execute_script(
            "arguments[0].scrollIntoView({block:'center'}); arguments[0].click();",
            btn,
        )
        logger.info("clicked %s", label)
        return label

    def read_sellable_qty(self) -> Optional[int]:
        panel = wait_visible(self.driver, (By.CSS_SELECTOR, "app-dashboard-common-order-panel"), timeout=10)
        raw = panel.text or ""
        found_any = False
        for label in ("قابل فروش", "موجودی", "مانده"):
            m = re.search(re.escape(label) + r"[^\d۰-۹]{0,12}([\d٬,]+)", raw)
            if m:
                found_any = True
                value = parse_int(m.group(1))
                if value is not None:
                    return value
        return 0 if found_any else None

    def read_holdings_qty(self) -> Optional[int]:
        """Units of the selected symbol from اطلاعات تکمیلی (دارایی), not the order-panel قابل فروش."""
        try:
            raw = self.driver.find_element(By.TAG_NAME, "body").text or ""
        except Exception:
            return None
        compact = re.sub(r"\s+", " ", raw)
        m = re.search(r"آستانه تعداد[^\d]{0,40}دارایی\s+([\d٬,]+)", compact)
        if not m:
            m = re.search(r"دارایی\s+([\d٬,]+)\s+زمان اعلام", compact)
        if not m:
            return None
        return parse_int(m.group(1))

    def _panel_is_symbol(self, symbol: str) -> bool:
        label = self.order_side_label("buy") or self.order_side_label("sell")
        return bool(label) and symbol in label

    def wait_until_sold(self, symbol: str, *, timeout: float = 90.0) -> bool:
        """True when قابل فروش is gone — toast «ارسال شد / هسته» is not a fill."""
        deadline = time.time() + timeout
        last: Optional[int] = None
        while time.time() < deadline:
            try:
                if not self._panel_is_symbol(symbol):
                    self.select_symbol(symbol)
                qty = self.read_sellable_qty()
                held = self.read_holdings_qty()
                last = qty if qty is not None else held
                logger.info("wait_until_sold %s sellable=%s holdings=%s", symbol, qty, held)
                if qty == 0 or held == 0:
                    return True
            except Exception:
                logger.exception("wait_until_sold poll failed symbol=%s", symbol)
            time.sleep(3)
        logger.warning("wait_until_sold timeout symbol=%s last=%s", symbol, last)
        return False

    def wait_until_bought(self, symbol: str, *, min_qty: int, timeout: float = 90.0) -> Optional[int]:
        """Return filled qty only when holdings/sellable reach min_qty; else None on timeout."""
        deadline = time.time() + timeout
        last: Optional[int] = None
        need = max(1, int(min_qty))
        while time.time() < deadline:
            try:
                if not self._panel_is_symbol(symbol):
                    self.select_symbol(symbol)
                qty = self.read_sellable_qty() or 0
                held = self.read_holdings_qty() or 0
                last = max(qty, held)
                logger.info(
                    "wait_until_bought %s sellable=%s holdings=%s need>=%s",
                    symbol,
                    qty,
                    held,
                    need,
                )
                if last >= need:
                    return last
            except Exception:
                logger.exception("wait_until_bought poll failed symbol=%s", symbol)
            time.sleep(3)
        logger.warning(
            "wait_until_bought timeout symbol=%s last=%s need>=%s",
            symbol,
            last,
            need,
        )
        return None

    def read_notification(self, timeout=8) -> Optional[str]:
        try:
            notif = wait_visible(self.driver, (By.CSS_SELECTOR, "app-notification"), timeout=timeout)
            text = (notif.text or "").strip()
            return text or None
        except TimeoutException:
            return None

    def save_debug(self, prefix: str = "error") -> None:
        if self.driver is None:
            logger.warning("debug artifact skipped; chrome session is closed")
            return
        try:
            png = self.artifact_dir / f"{prefix}.png"
            html = self.artifact_dir / f"{prefix}.html"
            self.driver.save_screenshot(str(png))
            html.write_text(self.driver.page_source or "", encoding="utf-8")
        except Exception:
            logger.exception("debug artifact failed")


    def cancel_open_orders(self, symbol: str | None = None) -> int:
        """Cancel visible open orders. Returns how many confirm clicks we attempted."""
        driver = self.driver
        self.ensure_dashboard()
        cancelled = 0
        try:
            tab = None
            for xpath in (
                "//a[contains(., 'سفارشات') and not(contains(., 'نماد')) and not(contains(., 'پیش'))]",
                "//a[contains(., 'سفارشات')]",
            ):
                els = driver.find_elements(By.XPATH, xpath)
                if els:
                    tab = els[0]
                    break
            if tab is not None:
                driver.execute_script("arguments[0].click();", tab)
                time.sleep(1.2)
            if symbol:
                try:
                    box = driver.find_element(By.CSS_SELECTOR, "lib-open-orders input#ff")
                    set_native_value(driver, box, symbol)
                    box.send_keys(Keys.ENTER)
                    time.sleep(0.8)
                except Exception:
                    logger.exception("open-order symbol filter failed")
            try:
                tab_sym = driver.find_elements(By.XPATH, "//a[contains(., 'سفارشات نماد')]")
                if tab_sym:
                    driver.execute_script("arguments[0].click();", tab_sym[0])
                    time.sleep(1.0)
            except Exception:
                pass
            header = driver.find_elements(
                By.CSS_SELECTOR, "lib-open-orders input.ag-checkbox-input"
            )
            for box in header:
                try:
                    driver.execute_script("arguments[0].click();", box)
                    time.sleep(0.2)
                except Exception:
                    pass
            btns = driver.find_elements(
                By.CSS_SELECTOR, "lib-open-orders button[ngbtooltip='حذف گروهی سفارشات']"
            )
            if not btns:
                btns = driver.find_elements(
                    By.XPATH, "//button[contains(@ngbtooltip,'حذف') or contains(., 'لغو')]"
                )
            for btn in btns:
                try:
                    if not btn.is_enabled():
                        continue
                    driver.execute_script("arguments[0].click();", btn)
                    cancelled += 1
                    time.sleep(0.6)
                except Exception:
                    logger.exception("cancel click failed")
            for xpath in (
                "//button[contains(., 'تأیید')]",
                "//button[contains(., 'تایید')]",
                "//button[contains(., 'بله')]",
                "//button[contains(., 'حذف')]",
            ):
                for b in driver.find_elements(By.XPATH, xpath):
                    try:
                        if b.is_displayed():
                            driver.execute_script("arguments[0].click();", b)
                            time.sleep(0.5)
                    except Exception:
                        pass
            logger.info("cancel_open_orders symbol=%s clicks=%s", symbol, cancelled)
        except Exception:
            logger.exception("cancel_open_orders failed")
        return cancelled

    def place_limit(
        self,
        *,
        symbol: str,
        side: str,
        price: int,
        quantity: int,
        actually_click: bool,
    ) -> tuple[str, Optional[str]]:
        self.ensure_dashboard()
        self.select_symbol(symbol)
        high, low = self.read_threshold_prices()
        if side == "sell":
            limited = int(low)
        elif side == "buy":
            limited = self.clamp_price(int(price))
        else:
            limited = self.clamp_price(int(price))
        logger.info(
            "place_limit %s %s qty=%s ticket=%s quote=%s band=%s-%s",
            side, symbol, quantity, limited, price, low, high,
        )
        self.fill_order_panel(limited, int(quantity))
        word = "خرید" if side == "buy" else "فروش"
        btn = wait_clickable(
            self.driver,
            (By.XPATH, f"//app-dashboard-common-order-panel//button[contains(., '{word}')]"),
            timeout=10,
        )
        label = (btn.text or "").replace("\n", " ").strip()
        if symbol not in label:
            raise RuntimeError(f"button {label} is not {symbol}")
        # Let Angular settle, then refill — it often resets ceiling/qty=1 during delays.
        time.sleep(self.confirm_seconds)
        self.fill_order_panel(limited, int(quantity))
        btn = wait_clickable(
            self.driver,
            (By.XPATH, f"//app-dashboard-common-order-panel//button[contains(., '{word}')]"),
            timeout=10,
        )
        label = (btn.text or "").replace("\n", " ").strip()
        if symbol not in label:
            raise RuntimeError(f"button {label} is not {symbol}")
        if not actually_click:
            logger.info("DRY_RUN skip click %s", label)
            return f"DRY_RUN:{label}", None
        self.driver.execute_script(
            "arguments[0].scrollIntoView({block:'center'}); arguments[0].click();",
            btn,
        )
        logger.info("clicked %s @ %s x%s", label, limited, quantity)
        time.sleep(3)
        notif = self.read_notification()
        return label, notif
