import Cocoa

// MARK: - 配置
let kURL      = ProcessInfo.processInfo.environment["VDL_STUB_URL"]
                ?? "https://download.hanyuxz.top/VideoDownloader.dmg"
/// R2 拉不动时自动切到国内直连备源
let kFallback = ProcessInfo.processInfo.environment["VDL_STUB_FALLBACK"]
                ?? "http://8.138.223.3:8888/dist/VideoDownloader.dmg"
let kOutName  = ProcessInfo.processInfo.environment["VDL_STUB_OUT"] ?? "VideoDownloader.dmg"
let kThreads  = 8
let kCurl     = "/usr/bin/curl"

final class AppDelegate: NSObject, NSApplicationDelegate {
    var window: NSWindow!
    var bar: NSProgressIndicator!
    var titleLabel: NSTextField!
    var detailLabel: NSTextField!
    var cancelButton: NSButton!

    var dest: URL!
    var workDir: URL!
    var total: Int64 = 0
    var ranges: [(Int64, Int64)] = []
    var procs: [Process] = []
    var usedFallback: [Bool] = []
    var retries: [Int] = []
    var timer: Timer?
    var cancelled = false
    var finished = false
    var lastBytes: Int64 = 0
    var lastTime = Date()
    var speed: Double = 0

    // MARK: 生命周期
    func applicationDidFinishLaunching(_ n: Notification) {
        buildUI()
        fetchSize()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { true }

    // MARK: 界面
    func buildUI() {
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 470, height: 200),
                         styleMask: [.titled, .closable, .miniaturizable],
                         backing: .buffered, defer: false)
        w.title = "视频工坊 · 加速下载"
        w.center()
        w.isReleasedWhenClosed = false
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 470, height: 200))

        titleLabel = NSTextField(labelWithString: "正在准备…")
        titleLabel.frame = NSRect(x: 28, y: 144, width: 414, height: 26)
        titleLabel.font = NSFont.systemFont(ofSize: 17, weight: .semibold)
        v.addSubview(titleLabel)

        detailLabel = NSTextField(labelWithString: "连接中…")
        detailLabel.frame = NSRect(x: 28, y: 116, width: 414, height: 20)
        detailLabel.font = NSFont.systemFont(ofSize: 12)
        detailLabel.textColor = .secondaryLabelColor
        v.addSubview(detailLabel)

        bar = NSProgressIndicator(frame: NSRect(x: 28, y: 88, width: 414, height: 12))
        bar.style = .bar
        bar.isIndeterminate = false
        bar.minValue = 0
        bar.maxValue = 100
        v.addSubview(bar)

        cancelButton = NSButton(title: "取消", target: self, action: #selector(cancelTapped))
        cancelButton.frame = NSRect(x: 350, y: 30, width: 92, height: 32)
        cancelButton.bezelStyle = .rounded
        v.addSubview(cancelButton)

        w.contentView = v
        window = w
        w.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    // MARK: 取大小
    func fetchSize(tryFallback: Bool = false) {
        let urlStr = tryFallback ? kFallback : kURL
        var req = URLRequest(url: URL(string: urlStr)!)
        req.httpMethod = "HEAD"
        req.cachePolicy = .reloadIgnoringLocalCacheData
        req.timeoutInterval = 20
        URLSession.shared.dataTask(with: req) { [weak self] _, resp, err in
            guard let self = self else { return }
            let n = (resp as? HTTPURLResponse)?.expectedContentLength ?? -1
            DispatchQueue.main.async {
                if err == nil && n > 0 {
                    self.begin(size: Int64(n), fallbackOnly: tryFallback)
                } else if !tryFallback {
                    self.fetchSize(tryFallback: true)
                } else {
                    self.fail("连不上下载服务器（主源与备源都不可用）")
                }
            }
        }.resume()
    }

    // MARK: 开始
    func begin(size: Int64, fallbackOnly: Bool) {
        total = size
        titleLabel.stringValue = "正在加速下载"

        let dl = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
        dest = dl.appendingPathComponent(kOutName)
        try? FileManager.default.removeItem(at: dest)

        workDir = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("vdlfastdl-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: workDir, withIntermediateDirectories: true)

        let per = (size + Int64(kThreads) - 1) / Int64(kThreads)
        for i in 0..<kThreads {
            let s = Int64(i) * per
            if s >= size { break }
            ranges.append((s, min(size - 1, s + per - 1)))
        }
        usedFallback = Array(repeating: fallbackOnly, count: ranges.count)
        retries = Array(repeating: 0, count: ranges.count)

        for i in 0..<ranges.count { spawn(i) }

        lastTime = Date(); lastBytes = 0
        timer = Timer.scheduledTimer(withTimeInterval: 0.35, repeats: true) { [weak self] _ in
            self?.tick()
        }
    }

    func partURL(_ i: Int) -> URL { workDir.appendingPathComponent("part\(i)") }

    func spawn(_ i: Int) {
        let (s, e) = ranges[i]
        let url = usedFallback[i] ? kFallback : kURL
        try? FileManager.default.removeItem(at: partURL(i))

        let p = Process()
        p.executableURL = URL(fileURLWithPath: kCurl)
        p.arguments = [
            "-sS", "--http1.1", "--retry", "2", "--retry-delay", "1",
            "--connect-timeout", "20", "--max-time", "900",
            "-r", "\(s)-\(e)", "-o", partURL(i).path, url
        ]
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async { self?.partDone(i, code: proc.terminationStatus) }
        }
        procs.append(p)
        do { try p.run() } catch {
            fail("无法启动下载进程：\(error.localizedDescription)")
        }
    }

    func partDone(_ i: Int, code: Int32) {
        if cancelled || finished { return }
        let (s, e) = ranges[i]
        let want = e - s + 1
        let got = (try? FileManager.default.attributesOfItem(atPath: partURL(i).path)[.size] as? Int64) ?? 0

        if code == 0 && got == want {
            checkAllDone()
            return
        }
        // 失败：先原源重试一次，再换备源重试一次
        if retries[i] < 2 {
            retries[i] += 1
            if retries[i] == 2 { usedFallback[i] = true }
            spawn(i)
        } else {
            fail("分片 \(i + 1) 下载失败（\(got)/\(want) 字节）")
        }
    }

    func checkAllDone() {
        for i in 0..<ranges.count {
            let (s, e) = ranges[i]
            let want = e - s + 1
            let got = (try? FileManager.default.attributesOfItem(atPath: partURL(i).path)[.size] as? Int64) ?? 0
            if got != want { return }        // 还有没完成的
        }
        assemble()
    }

    // MARK: 进度
    func tick() {
        guard total > 0 else { return }
        var got: Int64 = 0
        for i in 0..<ranges.count {
            let sz = (try? FileManager.default.attributesOfItem(atPath: partURL(i).path)[.size] as? Int64) ?? 0
            got += sz
        }
        let pct = min(100, Double(got) / Double(total) * 100)
        bar.doubleValue = pct

        let now = Date()
        let dt = now.timeIntervalSince(lastTime)
        if dt >= 0.9 {
            speed = Double(got - lastBytes) / dt
            lastBytes = got
            lastTime = now
        }
        detailLabel.stringValue = String(format: "%.0f%% · %.0f / %.0f MB · %.1f MB/s · %d 线程",
                                         pct,
                                         Double(got) / 1048576.0,
                                         Double(total) / 1048576.0,
                                         speed / 1048576.0,
                                         ranges.count)
    }

    // MARK: 合并
    func assemble() {
        guard !finished else { return }
        finished = true
        timer?.invalidate()
        titleLabel.stringValue = "正在合并文件…"
        detailLabel.stringValue = "请稍候，马上就绪"

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            FileManager.default.createFile(atPath: self.dest.path, contents: nil)
            guard let out = try? FileHandle(forWritingTo: self.dest) else {
                DispatchQueue.main.async { self.fail("无法写入「下载」文件夹") }
                return
            }
            do {
                for i in 0..<self.ranges.count {
                    let input = try FileHandle(forReadingFrom: self.partURL(i))
                    while true {
                        let chunk = input.readData(ofLength: 4 << 20)
                        if chunk.isEmpty { break }
                        try out.write(contentsOf: chunk)
                    }
                    try input.close()
                }
                try out.close()
            } catch {
                DispatchQueue.main.async { self.fail("合并失败：\(error.localizedDescription)") }
                return
            }
            let sz = (try? FileManager.default.attributesOfItem(atPath: self.dest.path)[.size] as? Int64) ?? 0
            try? FileManager.default.removeItem(at: self.workDir)
            DispatchQueue.main.async {
                guard sz == self.total else {
                    self.fail("文件大小不符（\(sz) / \(self.total)）")
                    return
                }
                self.bar.doubleValue = 100
                self.titleLabel.stringValue = "下载完成"
                self.detailLabel.stringValue = "已保存到「下载」文件夹，正在打开…"
                self.cancelButton.title = "完成"
                self.cancelButton.action = #selector(self.closeApp)
                NSWorkspace.shared.activateFileViewerSelecting([self.dest])
                NSWorkspace.shared.open(self.dest)
            }
        }
    }

    // MARK: 失败 / 取消
    func fail(_ msg: String) {
        if cancelled { return }
        finished = true
        timer?.invalidate()
        procs.forEach { if $0.isRunning { $0.terminate() } }
        if let d = workDir { try? FileManager.default.removeItem(at: d) }
        bar.doubleValue = 0
        titleLabel.stringValue = "下载失败"
        detailLabel.stringValue = msg
        cancelButton.title = "关闭"
        cancelButton.action = #selector(closeApp)

        let a = NSAlert()
        a.messageText = "加速下载失败"
        a.informativeText = msg + "\n\n可以改用浏览器直接下载：\n" + kURL
        a.addButton(withTitle: "好")
        a.runModal()
    }

    @objc func cancelTapped() {
        cancelled = true
        finished = true
        timer?.invalidate()
        procs.forEach { if $0.isRunning { $0.terminate() } }
        if let d = workDir { try? FileManager.default.removeItem(at: d) }
        NSApp.terminate(nil)
    }

    @objc func closeApp() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
