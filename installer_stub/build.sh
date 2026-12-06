#!/bin/bash
# 构建 macOS「加速下载器」小工具
#   原生 Swift + Cocoa，无第三方依赖；用 8 个独立 curl 进程做 Range 并行下载
#   （关键：浏览器和 URLSession 的多线程在 HTTP/2 下都复用单条 TCP，等于单流，必须用独立连接）
# 产物：build/VDL-FastDL-mac.zip（约 0.7MB）
set -euo pipefail
cd "$(dirname "$0")"

APP_NAME="视频工坊下载"
APP="build/${APP_NAME}.app"
ICON="../desktop/icon.icns"

rm -rf build
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp Info.plist "$APP/Contents/Info.plist"
[ -f "$ICON" ] && cp "$ICON" "$APP/Contents/Resources/icon.icns"

xcrun swiftc -O -target arm64-apple-macos11.0 -framework Cocoa main.swift \
  -o "$APP/Contents/MacOS/VDLDownloader"

codesign --force --deep -s - "$APP"
/usr/bin/ditto -c -k --keepParent "$APP" "build/VDL-FastDL-mac.zip"
ls -lh "build/VDL-FastDL-mac.zip"
