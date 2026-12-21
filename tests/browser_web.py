"""可选本机浏览器回归。复用 HTTP 测试的临时采集器与账号。"""
import argparse
from pathlib import Path
from playwright.sync_api import sync_playwright, expect
from .test_web import WebTests


PIXELS = """canvas => {
  const c = document.createElement('canvas');
  c.width=120; c.height=80;
  const ctx=c.getContext('2d');
  ctx.drawImage(canvas,0,0,120,80);
  const pixels=ctx.getImageData(0,0,120,80).data;
  let count=0,left=120,right=0,top=80,bottom=0,sum=0;
  for(let i=0;i<pixels.length;i+=4){
    if(pixels[i+3]<235)continue;
    const x=(i/4)%120,y=Math.floor(i/480);
    count++; left=Math.min(left,x);right=Math.max(right,x);
    top=Math.min(top,y);bottom=Math.max(bottom,y);
    sum+=pixels[i]*x+pixels[i+1]*y;
  }
  return [count,left,right,top,bottom,sum];
}"""


def run(server, browser, screens):
    errors = []
    url = f"http://127.0.0.1:{server.port}/"

    def page_for(width, height):
        page = browser.new_page(viewport={"width": width, "height": height}, has_touch=width < 800)
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda line: print(line.text[:200]) if line.type == "warning" else None)
        page.goto(url)
        expect(page.locator("#clock")).to_have_text("00:07.20")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if screens:
            page.screenshot(path=screens / f"desk-{width}.png", full_page=True)
        canvas = page.locator("#scene")
        count, left, right, top, bottom, total = canvas.evaluate(PIXELS)
        print(width, count, left, right, top, bottom, flush=True)
        assert count > 450 and left > 0 and right < 119 and top > 0 and bottom < 79
        canvas.press("ArrowRight")
        assert canvas.evaluate(PIXELS)[-1] != total
        return page

    def login(page, role):
        page.click("#account")
        page.select_option("select[name=actor]", role)
        page.fill("input[name=password]", server.passwords[role])
        page.click("#login button")

    try:
        pc = page_for(1440, 900)
        phone = page_for(390, 844)
        phone.tap("#xray")
        expect(phone.locator(".mark")).to_have_count(3)
        phone.tap("#solid")
        # 验证非整除时间跨度（如 7300 ms）在宽屏下仍划分多格刻度，不因整除限制退化到 2 格
        ticks = pc.evaluate("""async () => {
          const tl = await import('/static/timeline.js');
          const cur = tl.current();
          const sub = cur.frames.filter(f => f.t_ms >= 0 && f.t_ms <= 7300);
          const labels = [];
          const orig = CanvasRenderingContext2D.prototype.fillText;
          CanvasRenderingContext2D.prototype.fillText = function(text, ...rest) {
            if (typeof text === 'string' && text.endsWith('s')) labels.push(text);
            return orig.call(this, text, ...rest);
          };
          try {
            tl.replaceWindow({
              samples: sub, events: [], previous_temperature: null,
              tilt_progress_ms: sub.map(() => 0),
            }, cur.cfg, sub[0].t_ms, 7300);
          } finally {
            CanvasRenderingContext2D.prototype.fillText = orig;
          }
          // 恢复完整演示窗口
          tl.replaceWindow({
            samples: cur.frames, events: cur.events, previous_temperature: null,
            tilt_progress_ms: cur.frames.map(() => 0),
          }, cur.cfg, 7200, cur.last);
          return labels;
        }""")
        assert len(ticks) >= 6, f"非整除 7300ms 窗口不应退化到 2 格刻度：{ticks}"
        pc.click("#events")
        pc.click('[data-event="3"].event')
        expect(pc.locator("#detail .event")).to_have_count(2)
        pc.click("#locate")
        expect(pc.locator("#clock")).to_have_text("00:10.00")
        pc.click("#back")
        expect(pc.locator("#clock")).to_have_text("00:09.98")
        pc.click("#lab")
        expect(pc.locator("#sampling")).to_contain_text("2.20 g")
        expect(pc.locator("#tracks")).to_contain_text("2.3 g")
        pc.click("#close")
        login(pc, "shipper")
        pc.click("#check")
        expect(pc.locator("#checkResult")).to_contain_text("仿真自检")
        # 模拟发运前 409（未合盖）保留表单输入与 trip_id，恢复按钮后重试成功并自动进入现场跟随
        import json
        first_reject = {"done": False, "ids": []}
        def intercept_start(route):
            payload = json.loads(route.request.post_data or "{}")
            first_reject["ids"].append(payload.get("trip_id"))
            if not first_reject["done"]:
                first_reject["done"] = True
                route.fulfill(status=409, content_type="application/json",
                              body=json.dumps({"ok": False, "code": "lid_not_closed", "message": "箱盖尚未确认闭合"}))
                return
            route.continue_()
        pc.route("**/api/control/start", intercept_start)
        pc.fill('#dispatch input[name=task]', 'KEEP-TASK-4')
        pc.fill('#dispatch input[name=notes]', '保留备注测试')
        pc.click("#dispatch button")
        expect(pc.locator("#detail .error")).to_contain_text("箱盖尚未确认闭合")
        expect(pc.locator('#dispatch input[name=task]')).to_have_value('KEEP-TASK-4')
        expect(pc.locator('#dispatch input[name=notes]')).to_have_value('保留备注测试')
        expect(pc.locator("#dispatch button")).to_be_enabled()
        pc.click("#dispatch button")
        pc.unroute("**/api/control/start", intercept_start)
        assert len(first_reject["ids"]) == 2 and first_reject["ids"][0] == first_reject["ids"][1], first_reject
        expect(pc.locator("#drawer")).not_to_be_visible()
        expect(pc.locator(".source")).to_contain_text("跟随现场")
        login(phone, "receiver_a")
        pc.click("#sim")
        pc.click("#request")
        expect(phone.locator("#grant")).to_be_enabled()
        phone.context.set_offline(True)
        expect(phone.locator("#grant")).not_to_be_visible()
        phone.context.set_offline(False)
        expect(phone.locator("#grant")).to_be_enabled()
        if screens:
            phone.screenshot(path=screens / "approval.png")
        phone.tap("#grant")
        expect(phone.locator("#operating")).to_contain_text("一次许可")
        pc.click("#up")
        expect(phone.locator("#operating")).not_to_contain_text("一次许可")
        pc.click("#down")
        pc.click("#end")
        with pc.expect_download() as archive:
            pc.click("#export")
        assert archive.value.suggested_filename.endswith(".zip")
        # 删除 evidence.zip 后在历史页测试“重试归档”禁用防重复点击
        from blackbox.storage import trip_path as _trip_path
        _zip = _trip_path(server.app.state.data_dir, first_reject["ids"][0]).parent / "evidence.zip"
        _zip.unlink()
        retry_hits = []
        def count_retry(route):
            retry_hits.append(route.request.url)
            route.continue_()
        pc.route("**/api/control/end", count_retry)
        pc.click("#archive")
        retry_btn = pc.locator("#list button", has_text="重试归档")
        expect(retry_btn).to_be_visible()
        retry_btn.evaluate("el => { el.click(); el.click(); }")
        expect(pc.locator(".extra")).to_contain_text("可下载")
        pc.unroute("**/api/control/end", count_retry)
        assert len(retry_hits) == 1, retry_hits
        pc.click(".entry")
        pc.click("#info")
        expect(pc.locator("#stats")).to_contain_text("监测覆盖")
        pc.click("#close")
        print("browser OK")
    finally:
        if errors:
            raise AssertionError(errors)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--screens", type=Path)
    parser.add_argument("--channel", default="msedge")
    args = parser.parse_args()
    server = WebTests()
    try:
        server.setUp()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=args.channel)
            try:
                run(server, browser, args.screens)
            finally:
                browser.close()
    finally:
        server.doCleanups()
