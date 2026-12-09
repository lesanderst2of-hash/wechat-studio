"""Optional Playwright browser acceptance. No real provider requests or credentials."""
import json
import http.client
import os
from pathlib import Path
import threading
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from wechat_studio.control import ControlApp, ControlServer
from wechat_studio.control_page import HTML, CSS, JS
from wechat_studio.justone_sources.justone import HttpResponse

TOKEN = "browser-synthetic-token-NOT-REAL"


def main():
    out = Path(os.environ.get("CONTROL_SCREENSHOT_DIR", "reports/control-browser"))
    out.mkdir(parents=True, exist_ok=True)
    calls, external, errors = [], [], []
    def provider(request, timeout):
        calls.append(urlsplit(request.full_url).path)
        if "/zhihu/" in request.full_url:
            return HttpResponse(200, b'{"code":601}')
        return HttpResponse(200, json.dumps({"code": 0, "data": {"items": [{
            "id": "synthetic-1", "title": "&lt;img src=x onerror=alert(1)&gt; 合成测试",
            "excerpt": "模拟返回：" + TOKEN, "url": "javascript:alert(1)"}]}}).encode())
    app = ControlApp(allow_live=True)
    server = ControlServer(0, app)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    checks = []
    try:
        with patch("wechat_studio.justone_sources.justone._http", side_effect=provider), sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"), headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width":1440,"height":1000}, accept_downloads=True)
            # This runtime's managed browser blocks loopback navigation. Render locally
            # and bridge fetch to real loopback HTTP using Python; no browser network.
            page = context.new_page()
            page.set_default_timeout(8000)
            page.on("pageerror", lambda err: errors.append(str(err)))
            def bridge(path, init):
                if path not in ("/api/status", "/api/plan", "/api/search"):
                    external.append(path)
                    raise ValueError("external fetch blocked")
                conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
                headers = {**init.get("headers", {}), "Origin": f"http://127.0.0.1:{server.server_address[1]}"}
                try:
                    conn.request(init.get("method", "GET"), path, body=init.get("body", "").encode("utf-8") if "body" in init else None, headers=headers)
                    res = conn.getresponse()
                    return {"ok": res.status < 400, "value": json.loads(res.read())}
                finally:
                    conn.close()
            page.expose_function("controlTestBridge", bridge)
            def load_ui():
                page.set_content(HTML.replace('__CONTROL_KEY__', app.key)
                    .replace('<link rel="stylesheet" href="/app.css">', '')
                    .replace('<script src="/app.js" defer></script>', ''))
                page.add_style_tag(content=CSS)
                page.evaluate("""() => {
                  window.storageAccesses=0;
                  for(const name of ['localStorage','sessionStorage']) Object.defineProperty(window,name,{configurable:true,get(){window.storageAccesses++;throw Error('storage forbidden')}});
                  window.fetch=async(path,init)=>{const r=await window.controlTestBridge(path,init);return {ok:r.ok,json:async()=>r.value};};
                }""")
                page.add_script_tag(content=JS)
            load_ui()
            page.wait_for_function("document.getElementById('remaining').textContent==='3/3'")
            assert len(calls) == 0
            checks.append("initial_load_zero_provider_calls")
            page.click("#plan")
            page.wait_for_function("document.getElementById('mode').textContent.includes('计划')")
            assert len(calls) == 0
            checks.append("plan_button_zero_provider_calls")
            page.click("#demo")
            assert page.locator(".card").count() == 3
            page.locator("#details").evaluate("n=>n.open=false")
            page.screenshot(path=str(out / "desktop.png"), full_page=True)
            page.click('[data-filter="zhihu"]')
            assert page.locator(".card").count() == 1
            checks.append("demo_and_platform_filter")
            page.click('[data-filter="all"]')
            with page.expect_download() as info:
                page.click("#export")
            content = json.loads(Path(info.value.path()).read_text())
            assert content["mode"] == "demo" and len(content["items"]) == 3
            checks.append("json_download_valid")
            page.set_viewport_size({"width":390,"height":844})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.screenshot(path=str(out / "mobile.png"), full_page=True)
            checks.append("mobile_390_no_horizontal_overflow")
            page.set_viewport_size({"width":1440,"height":1000})
            def cancel(dialog): dialog.dismiss()
            page.once("dialog", cancel)
            page.click("#live")
            assert len(calls) == 0
            checks.append("cancelled_confirmation_zero_provider_calls")
            page.fill("#token", TOKEN)
            page.once("dialog", lambda dialog: dialog.accept())
            page.click("#live")
            page.wait_for_function("document.getElementById('remaining').textContent==='0/3'")
            assert len(calls) == 3 and page.locator(".card").count() == 2
            assert "余额不足" in page.locator("#platform-status").inner_text()
            assert page.locator("#token").input_value() == ""
            assert TOKEN not in page.locator("body").inner_text()
            assert page.locator("#cards img").count() == 0
            assert page.locator("#cards a").count() == 0
            assert page.locator("#live").is_disabled()
            checks.append("synthetic_live_partial_failure_token_redaction_xss_safety")
            assert page.evaluate("window.storageAccesses") == 0
            checks.append("no_browser_persistence")
            page.goto("about:blank")
            load_ui()
            page.wait_for_function("document.getElementById('remaining').textContent==='0/3'")
            assert page.locator(".card").count() == 2
            page.click("#refresh")
            assert len(calls) == 3
            checks.append("reload_and_status_recover_without_respending")
            page.screenshot(path=str(out / "partial-result.png"), full_page=True)
            assert not external and not errors, (external, errors)
            checks.append("no_external_browser_requests_or_js_errors")
            context.close()
            browser.close()
        print(json.dumps({"checks_passed": len(checks), "checks": checks,
                          "provider_calls": "3 synthetic; 0 real",
                          "browser_mode": "offline DOM with Python bridge to real loopback HTTP; direct browser loopback is policy-blocked", "external_browser_requests":0,
                          "js_errors": errors}, ensure_ascii=False, indent=2))
    finally:
        server.shutdown()
        server.server_close()
        worker.join(3)


if __name__ == "__main__":
    main()
