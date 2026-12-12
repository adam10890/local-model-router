from __future__ import annotations

import json

import pytest


def _hash(page) -> str:
    return page.evaluate("location.hash")


def test_ready_navigation_uses_real_dashboard_without_browser_errors(dashboard):
    dashboard.set_ready()
    dashboard.goto()
    page = dashboard.page

    assert "Your local AI is ready" in page.locator("#main h1").inner_text()
    home = page.locator("#main").inner_text()
    assert "Currently running" in home
    assert "Hermes selection" in home
    assert "Connection pin" in home
    assert "Loaded GGUF" in home
    assert "65,536 tokens" in home
    assert "qwen-chat" in page.locator(".model-name").inner_text()
    assert "Recommended for your system" not in home
    assert "Merged" not in home
    for route, heading in (
        ("chat", "Chat"),
        ("models", "Models"),
        ("connections", "Connections"),
        ("home", "Your local AI is ready"),
    ):
        page.locator(f'#simple-nav [data-route="{route}"]').click()
        assert _hash(page) == f"#/{route}"
        assert heading in page.locator("#main").inner_text()

    page.locator("#advanced-toggle").click()
    assert page.locator("#advanced-toggle").get_attribute("aria-expanded") == "true"
    page.locator('#advanced-nav [data-route="advanced/fleet"]').click()
    assert _hash(page) == "#/advanced/fleet"
    assert "Fleet" in page.locator("#main h1").inner_text()
    dashboard.assert_guards_clean()


def test_english_hebrew_and_theme_persist_after_reload(dashboard):
    dashboard.goto()
    page = dashboard.page
    html = page.locator("html")

    assert html.get_attribute("lang") == "en"
    assert html.get_attribute("dir") == "ltr"
    original_theme = html.get_attribute("data-theme")

    page.locator("#language-control").click()
    assert html.get_attribute("lang") == "he"
    assert html.get_attribute("dir") == "rtl"
    assert "ה־AI המקומי מוכן" in page.locator("#main h1").inner_text()
    assert "מודל שרץ עכשיו" in page.locator("#main").inner_text()

    page.locator("#theme-control").click()
    selected_theme = html.get_attribute("data-theme")
    assert selected_theme in {"light", "dark"}
    assert selected_theme != original_theme
    page.reload(wait_until="networkidle")
    page.locator("#main .page").wait_for(state="visible")

    assert html.get_attribute("lang") == "he"
    assert html.get_attribute("dir") == "rtl"
    assert html.get_attribute("data-theme") == selected_theme
    assert page.evaluate("localStorage.getItem('imperium.lang')") == "he"
    assert page.evaluate("localStorage.getItem('imperium.theme')") == selected_theme
    dashboard.assert_guards_clean()


@pytest.mark.parametrize("state", ["empty", "degraded", "error"])
def test_empty_degraded_and_error_states_are_actionable(dashboard, state):
    getattr(dashboard, f"set_{state}")()
    dashboard.goto()
    page = dashboard.page

    if state == "empty":
        assert "Let’s finish setup" in page.locator("#main h1").inner_text()
        assert "No model is running" in page.locator("#main").inner_text()
        assert page.locator("#alerts-count").is_hidden()
        assert page.locator('[data-route="setup"]').first.is_visible()
    elif state == "degraded":
        assert "needs attention" in page.locator("#main h1").inner_text().lower()
        assert page.locator("#alerts-count").inner_text() == "1"
        page.locator("#alerts-button").click()
        assert "server_stopped" in page.locator("#drawer-body").inner_text()
        page.locator('#drawer-body [data-route="advanced/fleet"]').click()
        assert _hash(page) == "#/advanced/fleet"
    else:
        assert page.locator("#alerts-count").inner_text() == "1"
        page.locator("#alerts-button").click()
        assert "could not load" in page.locator("#drawer-body").inner_text().lower()

    dashboard.assert_guards_clean()


def test_model_selection_and_hermes_pin_patch_success_and_failure(dashboard):
    dashboard.goto()
    page = dashboard.page

    page.locator('#simple-nav [data-route="models"]').click()
    page.locator('[data-model-tab="installed"]').click()
    page.locator('[data-action="choose-chat-model"][data-model="model-coder"]').click()
    assert _hash(page) == "#/chat"
    assert page.locator("#chat-model").input_value() == "model-coder"
    assert page.evaluate("localStorage.getItem('imperium.chatModel')") == "model-coder"

    page.locator('#simple-nav [data-route="connections"]').click()
    pin = page.locator("#hermes-pin-model")
    pin.wait_for(state="visible")
    pin.select_option("model-coder")
    page.locator('[data-action="pin-hermes"]').click()
    page.locator(".toast", has_text="Hermes connection pin saved").wait_for(state="visible")
    patch_calls = [call for call in dashboard.calls if call["method"] == "PATCH"]
    assert patch_calls[-1] == {
        "method": "PATCH",
        "path": "/harnesses/hermes/connections/default",
        "body": {"model": "model-coder"},
    }

    dashboard.patch_response.status = 500
    dashboard.patch_response.body = {"error": "pin_failed", "detail": "Pin update rejected"}
    dashboard.expect_http_failure()
    page.locator("#hermes-pin-model").select_option("model-chat")
    page.locator('[data-action="pin-hermes"]').click()
    page.locator(".toast", has_text="Pin update rejected").wait_for(state="visible")
    assert [call for call in dashboard.calls if call["method"] == "PATCH"][-1]["body"] == {
        "model": "model-chat"
    }
    dashboard.assert_guards_clean()


def test_gpu_swap_status_is_bilingual_and_blocks_relevant_chat(dashboard):
    dashboard.set_ready()
    gpu = dashboard.responses["/ui/status"].body["hermes_gpu"]
    gpu.update(
        {
            "desired": "qwen38_27b",
            "loaded": "ornith",
            "swapping": True,
            "phase": "loading",
            "duration_ms": 12000,
            "attempt": 2,
            "retry_after_seconds": 5,
        }
    )
    dashboard.goto("#/chat")
    page = dashboard.page

    text = page.locator("#main").inner_text()
    assert "Model change in progress" in text
    assert "Hermes selection: uncensored" in text
    assert "Connection pin: model-chat" in text
    assert "Loaded GGUF: qwen-chat" in text
    assert "Measured context: 65,536" in text
    assert "Load attempt 2/3" in text
    assert page.locator("#chat-input").is_disabled()
    assert page.locator("#chat-send").is_disabled()

    page.locator("#language-control").click()
    text = page.locator("#main").inner_text()
    assert "החלפת מודל בתהליך" in text
    assert "בחירה ב־Hermes: uncensored" in text
    assert page.locator("html").get_attribute("dir") == "rtl"
    dashboard.assert_guards_clean()


def test_gpu_swap_panel_covers_every_operator_phase(dashboard):
    dashboard.set_ready()
    dashboard.goto("#/chat")
    page = dashboard.page
    page.evaluate("localStorage.setItem('imperium.chatModel', 'uncensored')")
    gpu = dashboard.responses["/ui/status"].body["hermes_gpu"]
    cases = {
        "draining": "Draining active requests",
        "waiting_for_requests": "Waiting for an active response",
        "stopping": "Stopping server",
        "loading": "Loading model",
        "restoring": "Restoring previous model",
        "backoff": "Waiting before retry",
        "busy": "Another operation is running",
        "failed": "Failed",
        "stopped": "Stopped",
    }

    for phase, label in cases.items():
        gpu.update(
            {
                "desired": "qwen38_27b",
                "loaded": None if phase == "stopped" else "ornith",
                "swapping": phase not in {"failed", "stopped"},
                "phase": phase,
                "failure_code": "process_exited" if phase == "failed" else None,
                "retry_after_seconds": 42 if phase == "backoff" else None,
            }
        )
        dashboard.goto("#/chat")
        page.locator("#chat-model").select_option("uncensored")
        banner = page.locator('[data-hermes-gpu-phase="%s"]' % phase)
        assert label in banner.inner_text()
        assert page.locator("#chat-input").is_disabled(), phase
        assert page.locator("#chat-send").is_disabled(), phase

    dashboard.assert_guards_clean()


def test_chat_displays_output_limit_warning(dashboard):
    dashboard.set_ready()
    dashboard.responses["/v1/chat/completions"].body = {
        "model": "ornith",
        "choices": [
            {"message": {"content": "Partial answer"}, "finish_reason": "length"}
        ],
    }
    dashboard.goto("#/chat")
    page = dashboard.page
    page.locator("#chat-input").fill("Hello")
    page.locator("#chat-send").click()

    page.locator("#chat-messages", has_text="Partial answer").wait_for(state="visible")
    assert "answer may be incomplete" in page.locator("#chat-messages").inner_text()
    dashboard.assert_guards_clean()


def test_alert_drawer_and_advanced_navigation_are_keyboard_operable(dashboard):
    dashboard.set_degraded()
    dashboard.goto()
    page = dashboard.page

    advanced = page.locator("#advanced-toggle")
    advanced.focus()
    assert page.evaluate("document.activeElement.id") == "advanced-toggle"
    advanced.press("Enter")
    assert advanced.get_attribute("aria-expanded") == "true"

    alerts = page.locator("#alerts-button")
    alerts.focus()
    alerts.press("Enter")
    assert page.locator("#drawer").get_attribute("class").endswith("open")
    assert page.locator("#drawer").get_attribute("aria-modal") == "true"
    page.keyboard.press("Escape")
    assert "open" not in page.locator("#drawer").get_attribute("class").split()
    dashboard.assert_guards_clean()


def test_diagnostics_checks_failure_and_sanitized_download_in_english_and_hebrew(dashboard):
    dashboard.set_degraded()
    dashboard.goto("#/advanced/diagnostics")
    page = dashboard.page

    page.locator('[data-action="run-diagnostics"]').click()
    page.locator("table", has_text="slot reachable: chat").wait_for(state="visible")
    assert "slot did not respond" in page.locator("#main").inner_text()
    assert [call for call in dashboard.calls if call["path"] == "/diagnostics/report"]

    page.locator("#language-control").click()
    assert page.locator('[data-action="run-diagnostics"]').inner_text().strip().endswith("הרצת בדיקות")
    assert "ייצוא אבחון מסונן" in page.locator('[data-action="export-diagnostics"]').inner_text()

    with page.expect_download() as download_info:
        page.locator('[data-action="export-diagnostics"]').click()
    download = download_info.value
    assert download.suggested_filename == "imperium-diagnostics-20260828T123456Z.json"
    exported = download.path().read_text(encoding="utf-8")
    assert json.loads(exported)["schema_version"] == 1
    assert "api_key" not in exported.lower()
    assert "prompt" not in exported.lower()
    dashboard.assert_guards_clean()


@pytest.mark.parametrize(
    "viewport",
    [
        {"width": 1440, "height": 1000},
        {"width": 390, "height": 844},
    ],
    ids=["desktop", "mobile"],
)
def test_ready_dashboard_has_no_overflow_and_basic_accessibility_faults(dashboard, viewport):
    dashboard.page.set_viewport_size(viewport)
    dashboard.goto()
    result = dashboard.page.evaluate(
        """
        () => {
          const visible = node => !!(node.offsetWidth || node.offsetHeight || node.getClientRects().length);
          const ids = [...document.querySelectorAll('[id]')].map(node => node.id);
          const duplicates = [...new Set(ids.filter((id, index) => ids.indexOf(id) !== index))];
          const unnamedButtons = [...document.querySelectorAll('button')]
            .filter(visible)
            .filter(node => !(node.innerText.trim() || node.getAttribute('aria-label') || node.title))
            .map(node => node.id || node.outerHTML.slice(0, 80));
          const unlabeledControls = [...document.querySelectorAll('input, select, textarea')]
            .filter(visible)
            .filter(node => {
              const explicit = node.id && document.querySelector(`label[for="${CSS.escape(node.id)}"]`);
              return !(explicit || node.closest('label') || node.getAttribute('aria-label') || node.title);
            })
            .map(node => node.id || node.tagName);
          return {
            overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
            duplicates,
            unnamedButtons,
            unlabeledControls,
            imagesWithoutAlt: document.querySelectorAll('img:not([alt])').length,
            visibleH1: [...document.querySelectorAll('h1')].filter(visible).length,
          };
        }
        """
    )

    assert result == {
        "overflow": 0,
        "duplicates": [],
        "unnamedButtons": [],
        "unlabeledControls": [],
        "imagesWithoutAlt": 0,
        "visibleH1": 1,
    }
    dashboard.assert_guards_clean()


def test_local_storage_language_theme_and_chat_never_send_chat_or_foreign_request(dashboard):
    page = dashboard.page
    dashboard.goto()
    page.evaluate(
        """
        () => {
          localStorage.setItem('imperium.lang', 'he');
          localStorage.setItem('imperium.theme', 'dark');
          localStorage.setItem('imperium.chat', JSON.stringify([
            {role: 'user', content: '[redacted test message]'}
          ]));
        }
        """
    )
    dashboard.calls.clear()
    page.reload(wait_until="networkidle")
    page.locator('#simple-nav [data-route="chat"]').click()
    page.locator("#chat-messages").wait_for(state="visible")

    assert "[redacted test message]" in page.locator("#chat-messages").inner_text()
    assert page.locator("html").get_attribute("lang") == "he"
    assert page.locator("html").get_attribute("dir") == "rtl"
    assert page.locator("html").get_attribute("data-theme") == "dark"
    assert not [call for call in dashboard.calls if call["path"] == "/v1/chat/completions"]
    assert "[redacted test message]" not in str(dashboard.calls)
    dashboard.assert_guards_clean()


def test_chat_draft_caret_focus_and_scroll_survive_theme_language_and_status_updates(dashboard):
    dashboard.set_ready()
    page = dashboard.page
    dashboard.goto()
    page.evaluate(
        """
        () => {
          const rows = Array.from({length: 30}, (_, i) => ({
            role: i % 2 === 0 ? 'user' : 'assistant',
            content: 'Historical line ' + i + ' — ' + 'x'.repeat(120)
          }));
          localStorage.setItem('imperium.chat', JSON.stringify(rows));
        }
        """
    )
    page.reload(wait_until="networkidle")
    page.locator('#simple-nav [data-route="chat"]').click()
    page.locator("#chat-input").wait_for(state="visible")

    composer = page.locator("#chat-input")
    composer.focus()
    composer.fill("שלום עולם")
    page.evaluate("() => document.getElementById('chat-input').setSelectionRange(4, 4)")

    scroll_meta = page.evaluate(
        """
        () => {
          window.scrollTo(0, 240);
          return {
            docHeight: document.documentElement.scrollHeight,
            winHeight: window.innerHeight,
            scrollY: window.scrollY,
          };
        }
        """
    )
    assert scroll_meta["docHeight"] > scroll_meta["winHeight"]
    assert scroll_meta["scrollY"] == 240

    page.locator("#theme-control").click()
    page.locator("#language-control").click()
    page.evaluate("() => window.dispatchEvent(new Event('focus'))")
    page.wait_for_timeout(150)

    after = page.evaluate(
        """
        () => {
          const input = document.getElementById('chat-input');
          return {
            value: input.value,
            selectionStart: input.selectionStart,
            selectionEnd: input.selectionEnd,
            scrollY: window.scrollY,
            sendDisabled: document.getElementById('chat-send').disabled,
          };
        }
        """
    )
    assert after["value"] == "שלום עולם"
    assert after["selectionStart"] == 4
    assert after["selectionEnd"] == 4
    assert after["scrollY"] == 240
    assert after["sendDisabled"] is False

    # Focusing input directly and triggering background focus poll preserves activeElement too.
    page.evaluate(
        """
        () => {
          const input = document.getElementById('chat-input');
          input.focus();
          input.setSelectionRange(2, 5);
          window.dispatchEvent(new Event('focus'));
        }
        """
    )
    page.wait_for_timeout(150)
    focused = page.evaluate(
        """
        () => {
          const input = document.getElementById('chat-input');
          return {
            activeId: document.activeElement?.id,
            start: input.selectionStart,
            end: input.selectionEnd,
          };
        }
        """
    )
    assert focused == {"activeId": "chat-input", "start": 2, "end": 5}
    dashboard.assert_guards_clean()


def test_disconnect_marks_status_stale_and_late_older_reply_cannot_restore_ready(dashboard):
    import threading
    import time

    dashboard.set_ready()
    dashboard.goto()
    page = dashboard.page
    assert "Your local AI is ready" in page.locator("h1").inner_text()

    ready_body = dict(dashboard.responses["/ui/status"].body)
    ready_body["freshness"] = {"generation": 1, "checked_at": "2026-11-25T08:00:00Z", "stale_after_seconds": 30}
    counter = {"n": 0}
    lock = threading.Lock()

    def raced_status(route, _request):
        with lock:
            counter["n"] += 1
            idx = counter["n"]
        if idx == 1:
            time.sleep(0.35)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(ready_body),
            )
            return
        route.fulfill(
            status=503,
            content_type="application/json",
            body=json.dumps({"error": "status_unavailable"}),
        )

    page.route(f"{dashboard.base_url}/ui/status", raced_status)
    dashboard.expect_http_failure()

    # Fire slow check #1, then 40ms later fire wake check #2 which fails with 503 first.
    page.evaluate(
        """
        () => {
          window.dispatchEvent(new Event('focus'));
          setTimeout(() => window.dispatchEvent(new Event('focus')), 40);
        }
        """
    )
    page.locator('[data-status-freshness="unavailable"]').wait_for(state="visible")
    # Wait past check #1's 350ms completion to prove the late 200 ready reply is ignored.
    page.wait_for_timeout(450)
    assert page.locator('[data-status-freshness="unavailable"]').is_visible()
    assert "Your model server needs attention" in page.locator("h1").inner_text()
    assert "Status stale" in page.locator("#main").inner_text()
    dashboard.assert_guards_clean()


def test_setup_events_sse_eventsource_receives_resync_and_monotonic_events_in_browser(dashboard):
    page = dashboard.page
    sse_body = (
        'event: resync\n'
        'data: {"history":"lost","resync_required":true,"cursor":205,"oldest_id":6,"latest_id":205,"cancelled":false}\n\n'
        'event: setup\n'
        'data: {"id":205,"stage":"download","status":"running","detail":"chunk-205","progress":0.95}\n\n'
        'event: setup\n'
        'data: {"id":206,"stage":"download","status":"complete","detail":"chunk-206","progress":1.0}\n\n'
    )
    page.route(
        f"{dashboard.base_url}/setup/events*",
        lambda route, _req: route.fulfill(
            status=200,
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
            body=sse_body,
        ),
    )
    dashboard.goto()
    received = page.evaluate(
        """
        () => new Promise((resolve, reject) => {
          const resyncs = [];
          const setups = [];
          const es = new EventSource('/setup/events?after=1');
          const timer = setTimeout(() => { es.close(); reject(new Error('sse timeout')); }, 4000);
          es.addEventListener('resync', ev => resyncs.push(JSON.parse(ev.data)));
          es.addEventListener('setup', ev => {
            setups.push(JSON.parse(ev.data));
            if (setups.length >= 2) {
              clearTimeout(timer);
              es.close();
              resolve({resyncs, ids: setups.map(x => x.id)});
            }
          });
        })
        """
    )
    assert received["resyncs"][0]["resync_required"] is True
    assert received["resyncs"][0]["cursor"] == 205
    assert received["ids"] == [205, 206]
    dashboard.assert_guards_clean()


def test_live_now_renders_fixture_data_on_desktop_and_mobile(dashboard):
    from dataclasses import dataclass
    from pathlib import Path

    @dataclass
    class Response:
        status: int
        body: object

    dashboard.set_ready()
    dashboard.responses["/fleet/live"] = Response(
        200,
        {
            "ok": True,
            "fixture": True,
            "tasks": {
                "status": "ok",
                "lower_bound": False,
                "record_format": "lease",
                "untracked_pages": 0,
                "finished_omitted": 1,
                "groups": [
                    {
                        "id": "river",
                        "kind": "fanout",
                        "title": "river",
                        "members": [
                            {
                                "id": "river-crossing",
                                "title": "Fix the river crossing",
                                "page": "crossing",
                                "status": "running",
                                "attempt": 2,
                                "elapsed_s": 95,
                                "heartbeat_age_s": 4,
                                "model": "local",
                                "lane": "local:slot_chat",
                            },
                            {
                                "id": "river-map",
                                "title": "Draw the map",
                                "page": "map",
                                "status": "stale",
                                "attempt": 1,
                                "elapsed_s": 400,
                                "heartbeat_age_s": 180,
                                "model": "local",
                                "lane": "local:slot_chat",
                            },
                        ],
                    }
                ],
            },
            "allocation": {
                "status": "ok",
                "budget": {
                    "pool_tokens": 32768,
                    "budget_tokens": 14336,
                    "n_eff": 2,
                    "active_reservations": 2,
                    "cooling": False,
                    "kv_used_tokens": 6144,
                },
                "reservations": [
                    {"group": "river", "member": "crossing", "agent_id": "hermes"},
                    {"group": "river", "member": "map", "agent_id": "hermes"},
                ],
                "servers": [
                    {
                        "id": "slot_chat",
                        "role": "chat",
                        "port": 8080,
                        "reachable": True,
                        "model": "Qwen3.gguf",
                        "parallel_slots": 3,
                        "parallel": [
                            {"index": 0, "processing": True, "decoding": True, "occupant": "unknown"},
                            {"index": 2, "processing": False, "decoding": False, "occupant": "idle"},
                        ],
                        "serves": [
                            {
                                "who": "hermes",
                                "relation": "pin",
                                "label": "Hermes",
                                "lane": "local:slot_chat",
                                "model": "Qwen3.gguf",
                            },
                            {
                                "who": "pi",
                                "relation": "job",
                                "label": "Fix the river crossing",
                                "lane": "local:slot_chat",
                                "model": "local",
                            },
                        ],
                    },
                    {
                        "id": "utility_cpu",
                        "role": "utility",
                        "port": 8089,
                        "reachable": False,
                        "parallel": None,
                        "serves": [],
                    },
                ],
            },
            "models": {
                "hermes": {
                    "placement": "gpu",
                    "pin": "slot_chat",
                    "port": 8080,
                    "model": "Qwen3.gguf",
                    "lane": "local:slot_chat",
                    "gpu_profile_loaded": "local",
                },
                "workers": [
                    {
                        "id": "river-crossing",
                        "title": "Fix the river crossing",
                        "model": "local",
                        "lane": "local:slot_chat",
                        "placement": "gpu",
                    }
                ],
            },
            "routing": {"hermes_placement": "cpu_utility", "fanout_shifts_hermes": True, "holds": ["pi_fanout"]},
        },
    )
    dashboard.goto("#/now")
    page = dashboard.page
    page.get_by_text("Fix the river crossing").first.wait_for()
    assert page.locator("[data-fixture='true']").inner_text() == "Fixture data"
    assert "14336" in page.locator("#main").inner_text()
    assert "32768" in page.locator("#main").inner_text()
    assert "Caller unknown" in page.locator("#main").inner_text()
    assert "This server did not answer." in page.locator("#main").inner_text()
    assert "A Pi fanout moved Hermes to the CPU model" in page.locator("#main").inner_text()
    shots = Path("output/playwright/dashboard")
    shots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(shots / "live-now-desktop.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(400)
    page.screenshot(path=str(shots / "live-now-mobile.png"))
    page.locator("#main").screenshot(path=str(shots / "live-now-mobile-main.png"))
    page.evaluate("document.getElementById('language-control').click()")
    page.wait_for_timeout(400)
    assert page.locator("html").get_attribute("dir") == "rtl"
    assert "עכשיו" in page.locator("#main h1").inner_text()
    assert "נתוני דמה" in page.locator("[data-fixture='true']").inner_text()
    page.locator("#main").screenshot(path=str(shots / "live-now-mobile-he.png"))
    page.evaluate("document.getElementById('language-control').click()")
    assert page.locator("html").get_attribute("dir") == "ltr"
    page.set_viewport_size({"width": 1440, "height": 1000})
    dashboard.responses["/fleet/live"] = Response(503, {"error": "down"})
    dashboard.expect_http_failure()
    page.reload(wait_until="networkidle")
    page.locator("#main .page").wait_for()
    page.get_by_text("The live view did not answer.").wait_for()
    assert "14336" not in page.locator("#main").inner_text()
    page.locator('[data-route="home"]').click()
    dashboard.assert_guards_clean()
