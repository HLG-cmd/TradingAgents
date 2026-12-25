"""StockTwits fetch: transport-error resilience (#1024) and crypto symbol
mapping (#1113).

StockTwits lists crypto under ``<BASE>.X`` (Yahoo's ``BTC-USD`` 404s), and any
transport error must degrade to a placeholder rather than raise.
"""

from __future__ import annotations

import http.client
import ssl
import sys
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from tradingagents.dataflows import stocktwits


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    """Avoid real backoff sleeps during unit tests while preserving retry calls."""
    monkeypatch.setattr("time.sleep", lambda _seconds: None)


def _raise(exc):
    class _Resp:
        def __enter__(self_inner):
            return self_inner

        def __exit__(self_inner, *a):
            return False

        def read(self_inner):
            raise exc
    return _Resp()


@pytest.mark.unit
class TestStockTwitsResilience:
    @pytest.mark.parametrize(
        "exc",
        [
            http.client.IncompleteRead(b""),
            HTTPError("url", 503, "down", {}, None),
            TimeoutError("slow"),
        ],
    )
    def test_transport_errors_return_placeholder(self, exc):
        with patch.object(stocktwits, "urlopen", return_value=_raise(exc)):
            out = stocktwits.fetch_stocktwits_messages("NVDA")
        assert "unavailable" in out.lower()
        assert out.startswith("<stocktwits unavailable")

    def test_tls_error_skips_urllib_retries_and_falls_back_with_verify_true(self, monkeypatch):
        """URLError(SSLCertVerificationError) skips urllib retries and uses curl_cffi(verify=True)."""
        urlopen_calls = []
        sleeps = []
        cffi_kwargs = {}

        def fake_urlopen(req, timeout=None):
            urlopen_calls.append(req.full_url)
            raise URLError(ssl.SSLCertVerificationError(1, "Hostname mismatch"))

        class _FakeResp:
            status_code = 200

            def json(self):
                return {
                    "messages": [
                        {
                            "created_at": "2026-12-22T20:00:00Z",
                            "user": {"username": "qqq_bull"},
                            "entities": {"sentiment": {"basic": "Bullish"}},
                            "body": "QQQ holding support",
                        }
                    ]
                }

        def fake_get(url, **kwargs):
            cffi_kwargs.update(kwargs)
            return _FakeResp()

        monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
        fake_curl_cffi = SimpleNamespace(requests=SimpleNamespace(get=fake_get))
        with (
            patch.object(stocktwits, "urlopen", side_effect=fake_urlopen),
            patch.dict(sys.modules, {"curl_cffi": fake_curl_cffi}),
        ):
            out = stocktwits.fetch_stocktwits_messages("QQQ")

        assert len(urlopen_calls) == 1
        assert sleeps == []
        assert cffi_kwargs.get("verify") is True
        assert cffi_kwargs.get("impersonate") == "chrome"
        assert "Bullish: 1" in out

    def test_tls_error_when_fallback_also_fails_returns_placeholder(self):
        def fake_urlopen(req, timeout=None):
            raise URLError(ssl.SSLError("handshake failed"))

        with (
            patch.object(stocktwits, "urlopen", side_effect=fake_urlopen),
            patch.object(stocktwits, "_fetch_via_curl_cffi", return_value=None),
        ):
            out = stocktwits.fetch_stocktwits_messages("QQQ")
        assert out == "<stocktwits unavailable: URLError>"

    def test_429_retries_then_falls_back_to_curl_cffi_with_verify_true(self, monkeypatch):
        """HTTP 429 retries urllib with backoff, then falls back to curl_cffi(verify=True)."""
        urlopen_calls = []
        sleeps = []
        cffi_kwargs = {}

        def fake_urlopen(req, timeout=None):
            urlopen_calls.append(req.full_url)
            raise HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

        class _FakeResp:
            status_code = 200

            def json(self):
                return {
                    "messages": [
                        {
                            "created_at": "2026-12-25T15:00:00Z",
                            "user": {"username": "nvda_bull"},
                            "entities": {"sentiment": {"basic": "Bullish"}},
                            "body": "NVDA strong demand",
                        }
                    ]
                }

        def fake_get(url, **kwargs):
            cffi_kwargs.update(kwargs)
            return _FakeResp()

        monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
        fake_curl_cffi = SimpleNamespace(requests=SimpleNamespace(get=fake_get))
        with (
            patch.object(stocktwits, "urlopen", side_effect=fake_urlopen),
            patch.dict(sys.modules, {"curl_cffi": fake_curl_cffi}),
        ):
            out = stocktwits.fetch_stocktwits_messages("NVDA")

        assert len(urlopen_calls) == 3
        assert sleeps == [1.0, 2.0]
        assert cffi_kwargs.get("verify") is True
        assert cffi_kwargs.get("impersonate") == "chrome"
        assert "Bullish: 1" in out

    def test_429_when_fallback_also_fails_returns_placeholder(self):
        def fake_urlopen(req, timeout=None):
            raise HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

        with (
            patch.object(stocktwits, "urlopen", side_effect=fake_urlopen),
            patch.object(stocktwits, "_fetch_via_curl_cffi", return_value=None),
        ):
            out = stocktwits.fetch_stocktwits_messages("NVDA")
        assert out == "<stocktwits unavailable: HTTPError>"

    def test_is_tls_error_classification(self):
        assert stocktwits._is_tls_error(ssl.SSLCertVerificationError(1, "mismatch")) is True
        assert stocktwits._is_tls_error(URLError(ssl.SSLError("tls fail"))) is True
        assert stocktwits._is_tls_error(TimeoutError("slow")) is False
        assert stocktwits._is_tls_error(HTTPError("u", 503, "down", {}, None)) is False
        assert stocktwits._is_tls_error(None) is False


@pytest.mark.unit
class TestStockTwitsCryptoSymbols:
    @pytest.mark.parametrize(
        ("ticker", "expected"),
        [
            ("BTC-USD", "BTC.X"),
            ("eth-usd", "ETH.X"),
            ("SOL-USD", "SOL.X"),
            ("BTCUSD", "BTC.X"),      # undashed broker form
            ("BTC-USDT", "BTC.X"),    # stablecoin quote
            ("AMD", "AMD"),
            ("BRK-B", "BRK-B"),       # dashed class share: untouched
            ("GOLD", "GOLD"),         # real equity (aliases elsewhere): untouched here
            ("XYZ-USD", "XYZ-USD"),   # unknown base: not treated as crypto
        ],
    )
    def test_symbol_mapping(self, ticker, expected):
        assert stocktwits._stocktwits_symbol(ticker) == expected

    def test_crypto_pair_requests_dot_x_endpoint(self):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            raise TimeoutError("stop after capturing the URL")

        with patch.object(stocktwits, "urlopen", side_effect=fake_urlopen):
            stocktwits.fetch_stocktwits_messages("BTC-USD")
        assert "/symbol/BTC.X.json" in seen["url"]
