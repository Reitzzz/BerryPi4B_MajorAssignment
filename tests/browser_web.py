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
                cloud_errors = []
                check_cloud_mode(browser, cloud_errors)
                if cloud_errors:
                    raise AssertionError(cloud_errors)
            finally:
                browser.close()
    finally:
        server.doCleanups()
