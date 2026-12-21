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


def check_motion(page, screens):
    scene = page.locator("#scene")
    page.click("#reset")
    def state():
        return page.evaluate("async () => (await import('/static/timeline.js')).modelState()")

    # 同一任务内定位并取像，确保不依赖下一次动画回调。
    def jump(t):
        result = page.evaluate("""async ([t, pixels])=>{
          const {seek}=await import('/static/timeline.js');
          seek(t);
          const canvas=document.querySelector('#scene');
          return (new Function('return ('+pixels+')'))()(canvas);
        }""", [t, PIXELS])
        assert page.locator("#frame").inner_text() == f"T + {t} ms"
        return result

    flat = jump(7200)
    tilted = jump(10000)
    assert tilted[4]-tilted[3] > flat[4]-flat[3] or tilted[2]-tilted[1] < flat[2]-flat[1]-5
    assert scene.evaluate(PIXELS) == tilted
    opened = jump(14100)
    assert opened[1:5] != flat[1:5]
    for frame in (tilted, opened):
        count, left, right, top, bottom, _ = frame
        assert count > 450 and left > 0 and right < 119 and top > 0 and bottom < 79, frame
    if screens:
        page.locator("#viewport").screenshot(path=screens / f"open-{page.viewport_size['width']}.png")
    # 冲击帧、蜂鸣与声光同步，且动画不改写传感器测量值
    shock = jump(6000)
    assert shock[0] > 450 and state()["shockRingVisible"] is True
    assert "2.20" in page.locator("#values").inner_text()
    assert jump(10000) == tilted
    st_10000 = state()
    assert "60.0" in page.locator("#values").inner_text()
    assert st_10000["buzzOn"] is True and page.locator("#buzz.active").count() == 1
    assert st_10000["ledHex"] == 0xFF4938 and st_10000["ledHaloVisible"] is True
    assert page.locator("#led .dot.dim").count() == 0
    # 250 ms 红闪半周期同步（10000 ms 亮，10260 ms 暗）与静音段
    jump(10260)
    assert state()["ledHex"] == 0x4A1916 and page.locator("#led .dot.dim").count() == 1
    # 暂停态切换减少动效，无需重定位即刻刷新模型与页脚灯态
    page.emulate_media(reduced_motion="reduce")
    expect(page.locator("#led .dot.dim")).to_have_count(0)
    assert state()["reducedMotion"] is True and state()["ledHex"] == 0xFF4938
    page.emulate_media(reduced_motion="no-preference")
    expect(page.locator("#led .dot.dim")).to_have_count(1)
    assert state()["reducedMotion"] is False and state()["ledHex"] == 0x4A1916
    jump(13500)
    assert state()["buzzOn"] is False and page.locator("#buzz.active").count() == 0
    # 低性能模式切换与关闭恢复（检查 pixelRatio 与光晕即时恢复）
    jump(10000)
    page.click("#perf")
    expect(page.locator("#perf")).to_have_attribute("aria-pressed", "true")
    st_low = state()
    assert page.evaluate("document.body.classList.contains('low-perf')")
    assert st_low["lowPerf"] is True and st_low["pixelRatio"] == 1 and st_low["ledHaloVisible"] is False
    low_tilted = jump(10000)
    assert low_tilted[0] > 450 and "60.0" in page.locator("#values").inner_text()
    page.click("#perf")
    expect(page.locator("#perf")).to_have_attribute("aria-pressed", "false")
    assert state()["lowPerf"] is False and state()["ledHaloVisible"] is True
    # 甩动产生角速度后立刻 seek 再连续播放（instant=false），验证角速度已清零且测量值不变
    box = scene.bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(cx, cy)
    page.mouse.down()
    page.mouse.move(cx + 60, cy - 20, steps=3)
    page.mouse.up()
    jump(7900)
    before_tilt = page.evaluate("async () => (await import('/static/timeline.js')).current().frames.find(f => f.t_ms === 10000).tilt_deg")
    locked = state()
    assert locked["yawVel"] == 0 and locked["pitchVel"] == 0
    page.click("#play")
    page.wait_for_timeout(320)
    page.click("#play")
    after_play = state()
    assert abs(after_play["yaw"] - locked["yaw"]) < 1e-6 and abs(after_play["pitch"] - locked["pitch"]) < 1e-6
    assert after_play["rot"] > 0.05
    after_tilt = page.evaluate("async () => (await import('/static/timeline.js')).current().frames.find(f => f.t_ms === 10000).tilt_deg")
    assert after_tilt == before_tilt and abs(after_tilt - 60.0) < 0.1
    # 透视模式下声光引脚颜色同样实时同步
    page.click("#xray")
    jump(7200)
    assert state()["xray"] is True and state()["ledHex"] == 0xFFBD3C
    jump(10000)
    assert state()["ledHex"] == 0xFF4938
    page.click("#solid")
    page.click("#reset")
    jump(7200)


def check_no_webgl(browser, url, errors):
    # 1. 初始化无 WebGL
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    page.set_default_timeout(6000)
    page.on("pageerror", lambda error: errors.append(f"no-webgl: {error}"))
    page.add_init_script("""
      const orig = HTMLCanvasElement.prototype.getContext;
      HTMLCanvasElement.prototype.getContext = function(kind, ...rest) {
        if (kind === 'webgl' || kind === 'webgl2' || kind === 'experimental-webgl') return null;
        return orig.call(this, kind, ...rest);
      };
    """)
    page.goto(url)
    expect(page.locator("#clock")).to_have_text("00:07.20")
    expect(page.locator("#fallback")).to_be_visible()
    expect(page.locator("#fallback")).to_contain_text("三维不可用")
    expect(page.locator("#scene")).to_be_hidden()
    expect(page.locator(".mode")).to_be_hidden()
    expect(page.locator("#leaders")).to_be_hidden()
    page.evaluate("async () => { const { seek } = await import('/static/timeline.js'); seek(10000); }")
    expect(page.locator("#clock")).to_have_text("00:10.00")
    expect(page.locator("#values")).to_contain_text("60.0")
    expect(page.locator("#fallbackState")).to_contain_text("60.0°")
    page.close()

    # 2. 运行中展开态触发 webglcontextlost 降级：必须同步退出 expanded，恢复顶部栏与时间轴
    lost_page = browser.new_page(viewport={"width": 1280, "height": 800})
    lost_page.set_default_timeout(6000)
    lost_page.on("pageerror", lambda error: errors.append(f"context-lost: {error}"))
    lost_page.goto(url)
    expect(lost_page.locator("#clock")).to_have_text("00:07.20")
    lost_page.click("#expand")
    assert lost_page.evaluate("document.body.classList.contains('expanded')") is True
    lost_page.evaluate("document.querySelector('#scene').dispatchEvent(new Event('webglcontextlost', { cancelable: true }))")
    assert lost_page.evaluate("document.body.classList.contains('expanded')") is False
    expect(lost_page.locator("#expand")).to_have_attribute("aria-label", "展开视图")
    expect(lost_page.locator("#fallback")).to_be_visible()
    expect(lost_page.locator("header")).to_be_visible()
    expect(lost_page.locator("#timeline")).to_be_visible()
    expect(lost_page.locator("#fallbackState")).to_contain_text("0.0°")
    assert lost_page.evaluate("async () => (await import('/static/timeline.js')).modelState().degraded") is True
    lost_page.evaluate("async () => { const { seek } = await import('/static/timeline.js'); seek(10000); }")
    expect(lost_page.locator("#fallbackState")).to_contain_text("60.0°")
    lost_page.close()


def check_hardware_ui(browser, server, errors):
    """核对硬件模式下现场监测只提供实物采集且不显示仿真操作。"""
    import json
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    page = ctx.new_page()
    page.set_default_timeout(6000)
    page.on("pageerror", lambda error: errors.append(f"hardware-ui: {error}"))
    page.goto(f"http://127.0.0.1:{server.port}/")
    page.click("#account")
    page.select_option("select[name=actor]", "shipper")
    page.fill("input[name=password]", server.passwords["shipper"])
    lid_state = {"closed": False}
    page.route("**/api/control/status", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"ok": True, "mode": "hardware", "lid_closed": lid_state["closed"]})))
    submitted = []
    def reject_start(route):
        submitted.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=409, content_type="application/json",
                      body=json.dumps({"ok": False, "code": "lid_not_closed", "message": "箱盖尚未确认闭合"}))
    page.route("**/api/control/start", reject_start)
    page.click("#login button")
    expect(page.locator("#dispatch select[name=scenario]")).to_have_value("hardware")
    expect(page.locator("#dispatch select[name=scenario] option")).to_have_count(1)
    expect(page.locator("#dispatch select[name=scenario] option")).to_contain_text("实物采集")
    expect(page.locator("#operating")).to_contain_text("尚未合盖")
    expect(page.locator("#check")).to_be_visible()
    expect(page.locator("#shut")).to_have_count(0)
    # 填写自定义任务配置后提交失败（409），验证输入保留、箱盖状态独立刷新且重提复用原配置与 trip_id
    page.fill("#dispatch input[name=task]", "HW-KEEP-01")
    page.fill("#dispatch input[name=instrument]", "高精度陀螺仪")
    page.fill("#dispatch input[name=notes]", "合盖后直接重提")
    page.fill("#dispatch input[name=shock]", "2.4")
    page.fill("#dispatch input[name=tilt]", "42")
    page.fill("#dispatch input[name=rise]", "3.5")
    page.click("#dispatch button")
    expect(page.locator("#detail .error")).to_contain_text("箱盖尚未确认闭合")
    expect(page.locator("#dispatch button")).to_be_enabled()
    expect(page.locator("#dispatch input[name=task]")).to_have_value("HW-KEEP-01")
    expect(page.locator("#dispatch input[name=instrument]")).to_have_value("高精度陀螺仪")
    expect(page.locator("#dispatch input[name=notes]")).to_have_value("合盖后直接重提")
    lid_state["closed"] = True
    expect(page.locator("#operating")).to_contain_text("确认闭合")
    expect(page.locator("#dispatch input[name=task]")).to_have_value("HW-KEEP-01")
    page.click("#dispatch button")
    expect(page.locator("#detail .error")).to_contain_text("箱盖尚未确认闭合")
    assert len(submitted) == 2 and submitted[0]["scenario"] == "hardware", submitted
    assert submitted[0]["trip_id"] == submitted[1]["trip_id"], submitted
    assert submitted[1]["shipment"] == {"task": "HW-KEEP-01", "instrument": "高精度陀螺仪", "notes": "合盖后直接重提"}
    assert submitted[1]["thresholds"] == {"shock_g": 2.4, "tilt_deg": 42, "rise_c": 3.5}
    ctx.close()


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
        check_motion(page, screens)
        return page

    def login(page, role):
        page.click("#account")
        page.select_option("select[name=actor]", role)
        page.fill("input[name=password]", server.passwords[role])
        page.click("#login button")

    try:
        pc = page_for(1440, 900)
        phone = page_for(390, 844)
        # 窄屏触控指针拖动与双指捏合后立即切换透视，验证标注可读且落在视口内
        box = phone.locator("#scene").bounding_box()
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        phone.evaluate("""([cx, cy]) => {
          const el = document.querySelector('#scene');
          const fire = (type, id, x, y) => el.dispatchEvent(new PointerEvent(type, {
            bubbles: true, cancelable: true, pointerId: id, pointerType: 'touch', clientX: x, clientY: y
          }));
          fire('pointerdown', 11, cx, cy);
          fire('pointermove', 11, cx + 40, cy - 16);
          fire('pointerup', 11, cx + 40, cy - 16);
          fire('pointerdown', 12, cx - 30, cy);
          fire('pointerdown', 13, cx + 30, cy);
          fire('pointermove', 12, cx - 50, cy);
          fire('pointermove', 13, cx + 50, cy);
          fire('pointerup', 12, cx - 50, cy);
          fire('pointerup', 13, cx + 50, cy);
        }""", [cx, cy])
        assert phone.evaluate("async () => (await import('/static/timeline.js')).modelState().zoom") > 1.1
        phone.tap("#xray")
        expect(phone.locator("#xray")).to_have_attribute("aria-pressed", "true")
        expect(phone.locator(".mark")).to_have_count(3)
        vp = phone.locator("#viewport").bounding_box()
        for mark in phone.locator(".mark").all():
            mb = mark.bounding_box()
            assert mb and mb["x"] >= vp["x"] and mb["y"] >= vp["y"]
            assert mb["x"] + mb["width"] <= vp["x"] + vp["width"] + 1
            assert mb["y"] + mb["height"] <= vp["y"] + vp["height"] + 1
        if screens:
            phone.locator("#viewport").screenshot(path=screens / "xray-390.png")
        phone.tap("#solid")
        expect(phone.locator("#solid")).to_have_attribute("aria-pressed", "true")
        check_no_webgl(browser, url, errors)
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


def check_cloud_mode(browser, errors):
    from .test_edge_cloud import EdgeCloudTests
    from blackbox.edge_sync import EdgeSyncClient
    from blackbox.control import Command
    from blackbox.engine import Settings
    import time

    cloud = EdgeCloudTests()
    cloud.setUp()
    try:
        tid = "TR-" + "ab" * 16
        cloud.collector.submit(Command(
            "start", "shipper", tid, Settings(receiver_id="receiver_a"), "manual",
            shipment={"task": "CLOUD-UI", "instrument": "精密光谱仪", "notes": ""},
        ))
        time.sleep(0.25)
        sync = EdgeSyncClient(cloud.edge_dir, cloud.base_url, "pi4b-01", cloud.secret,
                              collector=cloud.collector, batch_size=2)
        sync.sync_once()
        # 等待设备超时离线，验证云端前端离线提示无闪烁且无现场控制按钮，同时部分采样显示可回放区间
        time.sleep(0.75)

        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(f"cloud-ui: {error}"))
        page.goto(cloud.base_url + "/")
        page.click("#account")
        page.select_option("select[name=actor]", "shipper")
        page.fill("input[name=password]", cloud.passwords["shipper"])
        page.click("#login button")
        expect(page.locator("#operating")).to_contain_text("云端远程副本")
        expect(page.locator("#operating")).to_contain_text("失联")
        expect(page.locator("#dispatch")).to_have_count(0)
        # 等待超过 1 秒确保定时轮询不会覆盖成“数据过期”
        page.wait_for_timeout(1200)
        expect(page.locator("#operating")).to_contain_text("云端远程副本")
        page.click("#close")
        page.click("#archive")
        expect(page.locator("#toggle")).to_have_count(0)
        page.click(".entry")
        expect(page.locator("#health")).to_contain_text("云端已同步可回放区间")

        # 验证云端事件先于采样到达（PENDING_SAMPLES）时可打开元数据与事件详情，且样本到达后自动恢复
        import json as _json
        tid_pending = "TR-" + "cd" * 16
        cloud.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_pending, "name": "先事件后采样", "source": "simulator",
                "settings_json": _json.dumps({"receiver_id": "receiver_a", "shock_g": 1.8}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 200, "scenario": "manual",
                "shipment_json": _json.dumps({"task": "PENDING-UI", "instrument": "示波器", "notes": ""}),
            },
            "events": [{
                "id": 1, "t_ms": 100, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.5, "peak_ms": 100,
            }],
            "diagnostics": [],
        })
        page.click("#archive")
        page.locator(".entry", has_text="PENDING-UI").click()
        expect(page.locator("#drawer")).not_to_be_visible()
        expect(page.locator("#health")).to_contain_text("采样补传中")
        expect(page.locator("#frame")).to_contain_text("采样补传中")
        expect(page.locator("#review")).to_be_disabled()
        expect(page.locator("#play")).to_be_disabled()
        page.click("#events")
        page.locator("#detail .event").first.click()
        expect(page.locator("#detail")).to_contain_text("关联采样补传中")
        expect(page.locator("#locate")).to_be_disabled()
        expect(page.locator("#toPeak")).to_be_disabled()
        # 模拟页面隐藏期间停止恢复轮询，切回可见后再继续恢复
        hidden_requests = []
        page.on("request", lambda req: hidden_requests.append(req.url) if f"/api/trips/{tid_pending}/" in req.url else None)
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        page.wait_for_timeout(150)
        hidden_requests.clear()
        page.wait_for_timeout(1400)
        assert not hidden_requests, f"页面隐藏期间不应继续轮询：{hidden_requests}"
        page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
          document.dispatchEvent(new Event('visibilitychange'));
        }""")
        # 第一批仅补传 0 ms：主界面切入 PARTIAL 可回放，但 100 ms 事件帧仍未到达、定位继续禁用
        cloud.store.sync_samples("pi4b-01", {
            "trip_id": tid_pending,
            "samples": [
                [0, 0.0, 0.0, 1.0, 22.0, 0, 0, None, 1.0, 0.0, 0.0, None, "ARMED", "GREEN", 0],
            ],
        })
        expect(page.locator("#play")).to_be_enabled(timeout=5000)
        expect(page.locator("#frame")).to_contain_text("T +")
        expect(page.locator("#locate")).to_be_disabled()
        expect(page.locator("#toPeak")).to_be_disabled()
        # 第二批补传 100 ms 与 200 ms：无需手动刷新，事件详情应继续自动恢复并启用定位按钮
        cloud.store.sync_samples("pi4b-01", {
            "trip_id": tid_pending,
            "samples": [
                [100, 0.0, 0.0, 2.5, 22.0, 0, 0, None, 2.5, 0.0, 0.0, None, "ARMED", "YELLOW", 0],
                [200, 0.0, 0.0, 1.0, 22.0, 0, 0, None, 1.0, 0.0, 0.0, None, "ARMED", "YELLOW", 0],
            ],
        })
        expect(page.locator("#locate")).to_be_enabled(timeout=5000)
        expect(page.locator("#toPeak")).to_be_enabled(timeout=5000)
        page.click("#close")

        # 验证设备在线但采集器不可用时明确提示“采集器暂不可用”，不伪装成仿真空闲
        cloud.store.heartbeat("pi4b-01", {
            "mode": "unknown", "collector_available": False, "lid_closed": False, "monitoring": None,
        })
        page.click("#sim")
        expect(page.locator("#operating")).to_contain_text("采集器暂不可用")
        expect(page.locator("#actions")).to_contain_text("已暂停远程审批")
        page.click("#close")
        page.close()

        # 验证钉钉群聊/卡片需认证深链接 ?trip=...&event=... 及恶意/错密码安全处理
        deep = browser.new_page(viewport={"width": 1280, "height": 800})
        deep.set_default_timeout(6000)
        deep.on("pageerror", lambda error: errors.append(f"cloud-deep: {error}"))
        # 无关查询键 ?foo_trip=1 不得误判为深链接并自动弹出登录框
        deep.goto(f"{cloud.base_url}/?foo_trip=1")
        expect(deep.locator("#clock")).to_have_text("00:07.20")
        expect(deep.locator("#login")).to_have_count(0)
        deep.goto(f"{cloud.base_url}/?trip={tid}&event=1")
        expect(deep.locator("#login")).to_be_visible()
        deep.select_option("select[name=actor]", "receiver_a")
        deep.fill("input[name=password]", "wrong-pass")
        deep.click("#login button")
        expect(deep.locator("#login")).to_be_visible()
        deep.fill("input[name=password]", cloud.passwords["receiver_a"])
        deep.click("#login button")
        expect(deep.locator(".tripid")).to_contain_text(tid[:11])

        # 云端缺采样（!trip.latest）但元数据与事件已同步且在线新鲜时，收货人仍应可执行远程审批
        if deep.locator("#drawer").is_visible():
            deep.click("#close")
        tid_no_samples_approve = "TR-" + "f8" * 16
        cloud.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_no_samples_approve, "name": "缺采样远程审批", "source": "simulator",
                "settings_json": _json.dumps({"receiver_id": "receiver_a", "shock_g": 1.8, "request_ttl_ms": 300000}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 4000, "scenario": "manual", "sign_requested": 1, "request_ms": 1000, "risk_ms": None,
                "shipment_json": _json.dumps({"task": "CLOUD-APPROVE-NO-SAMPLES", "instrument": "天平", "notes": ""}),
            },
            "events": [{
                "id": 1, "t_ms": 1000, "kind": "SIGN_REQUEST", "level": "INFO",
                "detail": "现场申请签收", "parent1": None, "parent2": None,
                "peak_g": None, "peak_ms": None,
            }],
            "diagnostics": [], "events_complete": True,
        })
        old_timeout = cloud.store.online_timeout_s
        cloud.store.online_timeout_s = 10.0
        try:
            cloud.store.heartbeat("pi4b-01", {
                "mode": "simulator", "collector_available": True, "lid_closed": True,
                "monitoring": {
                    "trip_id": tid_no_samples_approve, "scenario": "manual",
                    "t_ms": 4000, "request_ms": 1000, "risk_ms": None,
                    "grant_remaining_ms": 0, "reference_samples": 10, "baseline_c": 22.0,
                    "baseline_samples": 3, "tilt_elapsed_ms": 0, "peak_g": 1.0,
                    "sensors": {
                        "imu": {"state": "online", "last_ms": 4000},
                        "temperature": {"state": "online", "last_ms": 4000},
                        "lid": {"state": "online", "last_ms": 4000},
                        "button": {"state": "online", "last_ms": 4000},
                    },
                },
            })
            deep.click("#sim")
            expect(deep.locator("#operating")).to_contain_text("采样补传中（审批依据已就绪）")
            expect(deep.locator("#grant")).to_be_enabled()
            expect(deep.locator("#reject")).to_be_enabled()
            deep.click("#close")
        finally:
            cloud.store.online_timeout_s = old_timeout

        # 无采样（PENDING_SAMPLES）深链接：?trip=...&event=1 直接打开事件详情并禁用定位，样本补齐后自动启用
        tid_deep_pending = "TR-" + "de" * 16
        cloud.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_deep_pending, "name": "深链接无采样", "source": "simulator",
                "settings_json": _json.dumps({"receiver_id": "receiver_a", "shock_g": 1.8}),
                "status": "RUNNING", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 200, "scenario": "manual",
                "shipment_json": _json.dumps({"task": "DEEP-PENDING", "instrument": "天平", "notes": ""}),
            },
            "events": [{
                "id": 1, "t_ms": 100, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.6, "peak_ms": 100,
            }],
            "diagnostics": [],
        })
        deep.goto(f"{cloud.base_url}/?trip={tid_deep_pending}")
        expect(deep.locator("#drawer")).to_be_visible()
        expect(deep.locator("#dtitle")).to_have_text("行程信息")
        expect(deep.locator("#detail")).to_contain_text("已同步风险摘要")

        deep.goto(f"{cloud.base_url}/?trip={tid_deep_pending}&event=1")
        expect(deep.locator("#drawer")).to_be_visible()
        expect(deep.locator("#detail")).to_contain_text("关联采样补传中")
        expect(deep.locator("#locate")).to_be_disabled()
        expect(deep.locator("#toPeak")).to_be_disabled()
        # 第一批仅上传 0 ms：主界面退出 PENDING_SAMPLES，但 100 ms 关联事件帧未到，定位仍禁用
        cloud.store.sync_samples("pi4b-01", {
            "trip_id": tid_deep_pending,
            "samples": [
                [0, 0.0, 0.0, 1.0, 22.0, 0, 0, None, 1.0, 0.0, 0.0, None, "ARMED", "GREEN", 0],
            ],
        })
        expect(deep.locator("#play")).to_be_enabled(timeout=5000)
        expect(deep.locator("#locate")).to_be_disabled()
        expect(deep.locator("#toPeak")).to_be_disabled()
        # 第二批上传 100 ms、200 ms：深链接在不手动刷新下自动恢复定位与峰值按钮
        cloud.store.sync_samples("pi4b-01", {
            "trip_id": tid_deep_pending,
            "samples": [
                [100, 0.0, 0.0, 2.6, 22.0, 0, 0, None, 2.6, 0.0, 0.0, None, "ARMED", "YELLOW", 0],
                [200, 0.0, 0.0, 1.0, 22.0, 0, 0, None, 1.0, 0.0, 0.0, None, "ARMED", "YELLOW", 0],
            ],
        })
        expect(deep.locator("#locate")).to_be_enabled(timeout=5000)
        expect(deep.locator("#toPeak")).to_be_enabled(timeout=5000)

        # 终态行程采样已追平但事件帧永久缺失时，应明确提示缺失并停止轮询
        tid_perm_miss = "TR-" + "df" * 16
        cloud.store.sync_trip("pi4b-01", {
            "trip": {
                "id": tid_perm_miss, "name": "永久缺帧", "source": "simulator",
                "settings_json": _json.dumps({"receiver_id": "receiver_a", "shock_g": 1.8}),
                "status": "COMPLETED", "started_utc": "2026-12-18T12:00:00+00:00",
                "last_t_ms": 200, "scenario": "manual",
                "shipment_json": _json.dumps({"task": "PERM-MISS", "instrument": "天平", "notes": ""}),
            },
            "events": [{
                "id": 1, "t_ms": 100, "kind": "SHOCK", "level": "WARN",
                "detail": "合加速度超过 1.80 g", "parent1": None, "parent2": None,
                "peak_g": 2.6, "peak_ms": 100,
            }],
            "diagnostics": [],
        })
        cloud.store.sync_samples("pi4b-01", {
            "trip_id": tid_perm_miss,
            "samples": [
                [0, 0.0, 0.0, 1.0, 22.0, 0, 0, None, 1.0, 0.0, 0.0, None, "ARMED", "GREEN", 0],
                [200, 0.0, 0.0, 1.0, 22.0, 0, 0, None, 1.0, 0.0, 0.0, None, "ARMED", "GREEN", 0],
            ],
        })
        perm_reqs = []
        deep.on("request", lambda req: perm_reqs.append(req.url) if f"/api/trips/{tid_perm_miss}/" in req.url else None)
        deep.goto(f"{cloud.base_url}/?trip={tid_perm_miss}&event=1")
        expect(deep.locator("#detail")).to_contain_text("采样帧缺失")
        expect(deep.locator("#locate")).to_be_disabled()
        deep.wait_for_timeout(150)
        perm_reqs.clear()
        deep.wait_for_timeout(1400)
        assert not perm_reqs, f"终态永久缺帧不应继续轮询：{perm_reqs}"

        # 不存在的行程与非法/XSS 深链接参数均安全停留在默认公开样例
        deep.goto(f"{cloud.base_url}/?trip=TR-{'00' * 16}")
        expect(deep.locator(".tripid")).to_contain_text("DEMO-24")
        deep.goto(f"{cloud.base_url}/?trip=%3Cscript%3Ealert(1)%3C/script%3E&event=notnum")
        expect(deep.locator(".tripid")).to_contain_text("DEMO-24")
        deep.close()
    finally:
        cloud.doCleanups()


def check_offline_verify(browser, server, errors):
    """在真实浏览器断网模式下验证 /verify 对原包、篡改、不信任与畸形 ZIP 的本地离线验真与零上传行为。"""
    import base64
    import json
    import zipfile
    from tempfile import TemporaryDirectory
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from blackbox.verify import CHAIN_NAME, KEY_DIR_NAME, MANIFEST_NAME, PUBLIC_KEY_FILE, SIGNATURE_NAME

    # 从已有已完成行程里取一个带事件的 evidence.zip（在 run() 中已跑过完整行程）
    data_dir = server.app.state.data_dir
    trips_root = data_dir / "trips"
    archive = next(p for p in trips_root.glob("TR-*/evidence.zip"))
    pub_path = data_dir / KEY_DIR_NAME / PUBLIC_KEY_FILE
    pub_pem = pub_path.read_text(encoding="utf-8")
    other_pem = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")

    def repack(dst, mutator):
        with zipfile.ZipFile(archive, "r") as zin:
            items = {n: zin.read(n) for n in zin.namelist()}
        mutator(items)
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for n, d in items.items():
                zout.writestr(n, d)

    with TemporaryDirectory(prefix="bb-offv-") as tmp:
        tmp_dir = Path(tmp)
        z_missing = tmp_dir / "missing.zip"
        repack(z_missing, lambda m: m.pop("report.html"))

        z_mod = tmp_dir / "modified.zip"
        repack(z_mod, lambda m: m.__setitem__(
            "events.csv", m["events.csv"].decode("utf-8-sig").replace("OPEN_OK", "OPEN_UNAUTH", 1).encode("utf-8-sig")
            if "OPEN_OK" in m["events.csv"].decode("utf-8-sig")
            else m["events.csv"] + b"999,99999,SHOCK,WARN,fake,,,,\n"
        ))

        z_badsig = tmp_dir / "badsig.zip"
        def flip_sig(m):
            doc = json.loads(m[SIGNATURE_NAME].decode("utf-8"))
            raw = bytearray(base64.b64decode(doc["signature_b64"]))
            raw[0] ^= 0x01
            doc["signature_b64"] = base64.b64encode(bytes(raw)).decode("ascii")
            m[SIGNATURE_NAME] = json.dumps(doc).encode("utf-8")
        repack(z_badsig, flip_sig)

        z_legacy = tmp_dir / "legacy.zip"
        repack(z_legacy, lambda m: [m.pop(k, None) for k in (MANIFEST_NAME, SIGNATURE_NAME, CHAIN_NAME, "report.html")])

        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        page.set_default_timeout(6000)
        page.on("pageerror", lambda err: errors.append(f"verify: {err}"))
        page.goto(f"http://127.0.0.1:{server.port}/verify")
        expect(page.locator("h1")).to_contain_text("离线验真")

        # 真正断开浏览器网络并监控零上传
        ctx.set_offline(True)
        offline_reqs = []
        page.on("request", lambda req: offline_reqs.append(req.url))

        # 1. 原包 + 正确预信任公钥：三项全通过且开放沙箱 + 严格离线 CSP 预览
        page.fill("#keyText", pub_pem)
        page.set_input_files("#zipInput", str(archive))
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#cardSig .pill")).to_have_text("通过")
        expect(page.locator("#cardMembers .pill")).to_have_text("通过")
        expect(page.locator("#cardChain .pill")).to_have_text("通过")
        expect(page.locator("#previewWrap")).to_be_visible()
        srcdoc = page.locator("#reportFrame").get_attribute("srcdoc") or ""
        assert "Content-Security-Policy" in srcdoc and "default-src 'none'" in srcdoc

        # 2. 缺件（缺 report.html）：验真失败且不开放预览
        page.set_input_files("#zipInput", str(z_missing))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardSig .pill")).to_have_text("通过")
        expect(page.locator("#cardMembers .pill")).to_have_text("失败")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 3. 改行（篡改 events.csv）：验真失败且不开放预览
        page.set_input_files("#zipInput", str(z_mod))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardMembers .pill")).to_have_text("失败")
        expect(page.locator("#cardChain .pill")).to_have_text("失败")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 4. 替换公钥：验真失败且不开放预览
        page.fill("#keyText", other_pem)
        page.set_input_files("#zipInput", str(archive))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardSig .pill")).to_have_text("公钥不匹配")
        expect(page.locator("#cardMembers .pill")).to_have_text("通过")
        expect(page.locator("#cardChain .pill")).to_have_text("通过")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 5. 签名错误：验真失败且不开放预览
        page.fill("#keyText", pub_pem)
        page.set_input_files("#zipInput", str(z_badsig))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardSig .pill")).to_have_text("失败")
        expect(page.locator("#cardMembers .pill")).to_have_text("通过")
        expect(page.locator("#cardChain .pill")).to_have_text("通过")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 6. 历史无签名包：明确标示未签名且不开放预览
        page.set_input_files("#zipInput", str(z_legacy))
        expect(page.locator("#overall")).to_contain_text("历史无签名证据包")
        expect(page.locator("#cardSig .pill")).to_have_text("历史无签名包")
        expect(page.locator("#cardMembers .pill")).to_have_text("不可用")
        expect(page.locator("#cardChain .pill")).to_have_text("不可用")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 7. 篡改 report.html（注入外部资源）：验真失败且绝不注入预览 iframe
        z_report = tmp_dir / "tampered_report.zip"
        def tamper_report(m):
            html = m["report.html"].decode("utf-8")
            marker = '<img src="https://evil.example/track.png">'
            html = html.replace("</body>", marker + "</body>", 1) if "</body>" in html else html + marker
            m["report.html"] = html.encode("utf-8")
        repack(z_report, tamper_report)
        page.set_input_files("#zipInput", str(z_report))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardMembers .pill")).to_have_text("失败")
        expect(page.locator("#previewWrap")).to_be_hidden()
        assert (page.locator("#reportFrame").get_attribute("srcdoc") or "") == ""

        # 8. 压缩炸弹 ZIP：浏览器端在解压前按体积/压缩比拦截
        z_bomb = tmp_dir / "bomb.zip"
        with zipfile.ZipFile(z_bomb, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bz:
            bz.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
        page.set_input_files("#zipInput", str(z_bomb))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardMembers")).to_contain_text("压缩比异常")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 9. 低阶/恒等 Ed25519 公钥：浏览器端必须拒绝并禁止预览
        page.fill("#keyText", "01" + "00" * 31)
        page.set_input_files("#zipInput", str(archive))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardSig .pill")).to_have_text("公钥格式无效")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 10. 非法成员路径 ZIP：浏览器端拒绝
        page.fill("#keyText", pub_pem)
        z_trav = tmp_dir / "traversal.zip"
        with zipfile.ZipFile(z_trav, "w", compression=zipfile.ZIP_DEFLATED) as tz:
            tz.writestr("../evil.txt", b"x")
        page.set_input_files("#zipInput", str(z_trav))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardMembers")).to_contain_text("非法成员路径")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 11. ZIP64 成员重新打包的原包：恢复正确公钥后仍通过验真并允许 CSP 预览
        z_zip64 = tmp_dir / "zip64.zip"
        with zipfile.ZipFile(archive, "r") as zin, zipfile.ZipFile(z_zip64, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for name in zin.namelist():
                with zin.open(name) as src, zout.open(name, "w", force_zip64=True) as dst:
                    dst.write(src.read())
        page.fill("#keyText", pub_pem)
        page.set_input_files("#zipInput", str(z_zip64))
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#previewWrap")).to_be_visible()

        # 12. (#13) 缺失 manifest_sha256（即使未填公钥也报 INVALID）、非法 chain_file / 数组 chainDoc、越界 ZIP64 安全拒绝
        z_no_msha = tmp_dir / "no_msha.zip"
        def strip_msha(m):
            doc = json.loads(m[SIGNATURE_NAME].decode("utf-8"))
            doc.pop("manifest_sha256", None)
            m[SIGNATURE_NAME] = json.dumps(doc).encode("utf-8")
        repack(z_no_msha, strip_msha)
        page.fill("#keyText", "")
        # 手动改动公钥后必须立即清除旧 PASS 与预览
        expect(page.locator("#previewWrap")).to_be_hidden()
        expect(page.locator("#overall")).not_to_contain_text("验真通过")
        page.set_input_files("#zipInput", str(z_no_msha))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardSig .pill")).to_have_text("失败")
        expect(page.locator("#previewWrap")).to_be_hidden()

        z_bad_chain = tmp_dir / "bad_chain.zip"
        def empty_chain_file(m):
            doc = json.loads(m[MANIFEST_NAME].decode("utf-8"))
            doc["chain_file"] = ""
            m[MANIFEST_NAME] = json.dumps(doc).encode("utf-8")
        repack(z_bad_chain, empty_chain_file)
        page.fill("#keyText", pub_pem)
        page.set_input_files("#zipInput", str(z_bad_chain))
        expect(page.locator("#cardChain .pill")).to_have_text("失败")

        z_arr_chain = tmp_dir / "arr_chain.zip"
        repack(z_arr_chain, lambda m: m.__setitem__(CHAIN_NAME, b"[]"))
        page.set_input_files("#zipInput", str(z_arr_chain))
        expect(page.locator("#cardChain .pill")).to_have_text("失败")

        z_bad_z64 = tmp_dir / "bad_zip64.zip"
        z64_raw = bytearray(z_zip64.read_bytes())
        eocd_pos = z64_raw.rfind(b"PK\x05\x06")
        assert eocd_pos > 0
        # 在 EOCD 前注入一个 ZIP64 EOCD Locator，使其 64 位偏移高 32 位为 0x00200000（超出 Number.MAX_SAFE_INTEGER）
        bad_locator = (
            b"PK\x06\x07"
            + (0).to_bytes(4, "little")
            + (0).to_bytes(4, "little")
            + (0x00200000).to_bytes(4, "little")
            + (1).to_bytes(4, "little")
        )
        z_bad_z64.write_bytes(bytes(z64_raw[:eocd_pos]) + bad_locator + bytes(z64_raw[eocd_pos:]))
        page.set_input_files("#zipInput", str(z_bad_z64))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#cardMembers")).to_contain_text("超出安全整数范围")

        # 清空文件选择后必须立即清除旧 PASS 与预览
        page.set_input_files("#zipInput", str(archive))
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#previewWrap")).to_be_visible()
        page.set_input_files("#zipInput", [])
        expect(page.locator("#previewWrap")).to_be_hidden()
        expect(page.locator("#overall")).not_to_contain_text("验真通过")

        # 13. (P0 #18) 确定性并发竞态与文件读取异常测试（可控 Promise 门控 File.prototype.arrayBuffer / text）
        other_pub_path = tmp_dir / "other.pub"
        other_pub_path.write_text(other_pem, encoding="utf-8")
        page.evaluate("""() => {
            window.__origAB = File.prototype.arrayBuffer;
            window.__origText = File.prototype.text;
            window.__abGates = new Map();
            window.__textGates = new Map();
            window.__failAB = null;
            window.__failText = null;
            File.prototype.arrayBuffer = function() {
                if (window.__failAB && this.name === window.__failAB) {
                    return Promise.reject(new DOMException("模拟读取 ZIP 失败", "NotReadableError"));
                }
                const orig = window.__origAB.call(this);
                if (window.__abGates.has(this.name)) {
                    const gate = window.__abGates.get(this.name);
                    window.__abGates.delete(this.name);
                    return gate.promise.then(() => orig);
                }
                return orig;
            };
            File.prototype.text = function() {
                if (window.__failText && this.name === window.__failText) {
                    return Promise.reject(new DOMException("模拟读取公钥失败", "NotReadableError"));
                }
                const orig = window.__origText.call(this);
                if (window.__textGates.has(this.name)) {
                    const gate = window.__textGates.get(this.name);
                    window.__textGates.delete(this.name);
                    return gate.promise.then(() => orig);
                }
                return orig;
            };
            window.__armAB = (name) => {
                let res, rej;
                const promise = new Promise((r, j) => { res = r; rej = j; });
                window.__abGates.set(name, { promise, res, rej });
                window.__armedAB = window.__armedAB || {};
                window.__armedAB[name] = { res, rej };
            };
            window.__armText = (name) => {
                let res, rej;
                const promise = new Promise((r, j) => { res = r; rej = j; });
                window.__textGates.set(name, { promise, res, rej });
                window.__armedText = window.__armedText || {};
                window.__armedText[name] = { res, rej };
            };
        }""")

        # 13a. 慢有效包 -> 切快无效包：慢有效包后完成绝不可把 FAIL 覆盖为 PASS 或打开预览
        page.evaluate("() => window.__armAB('evidence.zip')")
        page.set_input_files("#zipInput", str(archive))
        assert page.evaluate("() => window.__abGates.size") == 0
        expect(page.locator("#overall")).to_contain_text("正在离线验真")
        page.set_input_files("#zipInput", str(z_badsig))
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#metaBox")).to_contain_text("badsig.zip")
        page.evaluate("() => window.__armedAB['evidence.zip'].res()")
        page.wait_for_timeout(200)
        expect(page.locator("#overall")).to_contain_text("验真未通过（FAIL）")
        expect(page.locator("#metaBox")).to_contain_text("badsig.zip")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 13b. 慢无效包 -> 切快有效包：慢无效包后完成（或后报错）绝不可把 PASS 覆盖为 FAIL
        page.evaluate("() => window.__armAB('missing.zip')")
        page.set_input_files("#zipInput", str(z_missing))
        assert page.evaluate("() => window.__abGates.size") == 0
        page.set_input_files("#zipInput", str(archive))
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#metaBox")).to_contain_text("evidence.zip")
        page.evaluate("() => window.__armedAB['missing.zip'].rej(new DOMException('late-fail'))")
        page.wait_for_timeout(200)
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#metaBox")).to_contain_text("evidence.zip")
        expect(page.locator("#previewWrap")).to_be_visible()

        # 13c. 连续切换公钥文件：慢旧公钥（other.pub）后完成绝不可覆盖快新公钥（device_ed25519.pub）
        page.evaluate("() => window.__armText('other.pub')")
        page.set_input_files("#keyInput", str(other_pub_path))
        assert page.evaluate("() => window.__textGates.size") == 0
        expect(page.locator("#previewWrap")).to_be_hidden()
        page.set_input_files("#keyInput", str(pub_path))
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        page.evaluate("() => window.__armedText['other.pub'].res()")
        page.wait_for_timeout(200)
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#previewWrap")).to_be_visible()

        # 13d. ZIP 读取异常与公钥读取异常：立即清除旧 PASS 与预览并展示错误，零未捕获异常
        page.evaluate("() => { window.__failAB = 'evidence.zip'; }")
        page.click("#runVerify")
        expect(page.locator("#overall")).to_contain_text("读取或验真文件失败")
        expect(page.locator("#previewWrap")).to_be_hidden()
        page.evaluate("() => { window.__failAB = null; }")
        page.click("#runVerify")
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")

        page.evaluate("() => { window.__failText = 'other.pub'; }")
        page.set_input_files("#keyInput", str(other_pub_path))
        expect(page.locator("#overall")).to_contain_text("读取公钥文件失败")
        expect(page.locator("#previewWrap")).to_be_hidden()
        expect(page.locator("#keyText")).to_have_value("")

        # 13e. (High 1) 新公钥读取延迟期间与读取失败后，不得回退使用旧公钥输出 PASS；手动输入可取消加载并恢复
        page.evaluate("() => { window.__failText = null; }")
        page.set_input_files("#keyInput", str(pub_path))
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#previewWrap")).to_be_visible()

        # 选择新公钥并延迟读取：立即清空旧公钥、禁用手动验真，且此时切换 ZIP 不触发旧公钥 PASS
        page.evaluate("() => window.__armText('other.pub')")
        page.set_input_files("#keyInput", str(other_pub_path))
        assert page.evaluate("() => window.__textGates.size") == 0
        expect(page.locator("#keyText")).to_have_value("")
        expect(page.locator("#runVerify")).to_be_disabled()
        expect(page.locator("#previewWrap")).to_be_hidden()
        page.set_input_files("#zipInput", str(z_badsig))
        expect(page.locator("#overall")).to_contain_text("正在读取外部公钥")
        expect(page.locator("#previewWrap")).to_be_hidden()
        page.set_input_files("#zipInput", str(archive))
        expect(page.locator("#overall")).to_contain_text("正在读取外部公钥")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 让新公钥读取失败后再次点击验真：仍保持读取失败，绝不回退旧公钥 PASS
        page.evaluate("() => window.__armedText['other.pub'].rej(new DOMException('模拟新公钥失败', 'NotReadableError'))")
        expect(page.locator("#overall")).to_contain_text("读取公钥文件失败")
        expect(page.locator("#runVerify")).to_be_enabled()
        page.click("#runVerify")
        expect(page.locator("#overall")).to_contain_text("读取公钥文件失败")
        expect(page.locator("#previewWrap")).to_be_hidden()

        # 手动粘贴新公钥可取消挂起的加载任务并正常验真
        page.set_input_files("#keyInput", [])
        page.evaluate("() => window.__armText('other.pub')")
        page.set_input_files("#keyInput", str(other_pub_path))
        assert page.evaluate("() => window.__textGates.size") == 0
        expect(page.locator("#runVerify")).to_be_disabled()
        page.fill("#keyText", pub_pem)
        expect(page.locator("#runVerify")).to_be_enabled()
        page.click("#runVerify")
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        page.evaluate("() => window.__armedText['other.pub'].res()")
        page.wait_for_timeout(150)
        expect(page.locator("#overall")).to_contain_text("验真通过（PASS）")
        expect(page.locator("#keyText")).to_have_value(pub_pem)

        # 离线点击“读取本机服务公钥”失败后同样使旧公钥失效，再次点击验真不得回退旧 PASS
        offline_reqs.clear()
        page.click("#fetchPubBtn")
        expect(page.locator("#overall")).to_contain_text("未能读取本机服务公钥")
        expect(page.locator("#keyText")).to_have_value("")
        expect(page.locator("#previewWrap")).to_be_hidden()
        page.click("#runVerify")
        expect(page.locator("#overall")).to_contain_text("未能读取本机服务公钥")
        expect(page.locator("#previewWrap")).to_be_hidden()
        # 仅保留离线验真期间的请求断言（不含主动点击 fetchPubBtn 触发的失败请求）
        offline_reqs[:] = [u for u in offline_reqs if not u.endswith("/api/device/public-key")]

        page.evaluate("""() => {
            File.prototype.arrayBuffer = window.__origAB;
            File.prototype.text = window.__origText;
        }""")

        assert offline_reqs == [], f"离线验真期间不得发出网络请求：{offline_reqs}"
        ctx.close()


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
                hw_errors = []
                check_hardware_ui(browser, server, hw_errors)
                if hw_errors:
                    raise AssertionError(hw_errors)
                cloud_errors = []
                check_cloud_mode(browser, cloud_errors)
                check_offline_verify(browser, server, cloud_errors)
                if cloud_errors:
                    raise AssertionError(cloud_errors)
            finally:
                browser.close()
    finally:
        server.doCleanups()
