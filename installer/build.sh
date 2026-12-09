#!/usr/bin/env bash
# Builds SMSGateway-Setup.exe (Windows, single file with embedded adb) and puts it into ../downloads/
# Requirements: Go 1.22+, curl, unzip. Works on macOS / Linux / WSL.
set -euo pipefail
cd "$(dirname "$0")"

VERSION="${VERSION:-1.2.0}"
PT_URL="https://dl.google.com/android/repository/platform-tools-latest-windows.zip"

if [ ! -f adb/adb.exe ] || [ "${REFRESH_ADB:-0}" = "1" ]; then
  echo "→ Downloading Android platform-tools for Windows"
  tmp="$(mktemp -d)"
  curl -fsSL "$PT_URL" -o "$tmp/pt.zip"
  unzip -q -o "$tmp/pt.zip" "platform-tools/adb.exe" "platform-tools/AdbWinApi.dll" "platform-tools/AdbWinUsbApi.dll" -d "$tmp"
  mkdir -p adb
  cp "$tmp"/platform-tools/{adb.exe,AdbWinApi.dll,AdbWinUsbApi.dll} adb/
  rm -rf "$tmp"
fi

echo "→ Building SMSGateway-Setup.exe v$VERSION"
mkdir -p dist
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath \
  -ldflags "-s -w -X main.version=$VERSION" \
  -o dist/SMSGateway-Setup.exe .

mkdir -p ../downloads
cp dist/SMSGateway-Setup.exe ../downloads/SMSGateway-Setup.exe
ls -lh ../downloads/SMSGateway-Setup.exe
echo "✓ Готово: downloads/SMSGateway-Setup.exe (шаблон; админка встраивает в него адрес сервера и код)"
