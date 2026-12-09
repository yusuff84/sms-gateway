#!/usr/bin/env bash
# Builds everything needed for zero-touch phone setup and puts it into downloads/:
#   downloads/sms-gateway.apk + app-info.json   — Android app (from ../sms-gateway-android or $ANDROID_PROJECT)
#   downloads/SMSGateway-Setup.exe              — Windows USB installer template
#
# Then either deploy the folder with the backend, or upload both files in
# Admin → Подключение телефонов → Файлы.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ANDROID_PROJECT="${ANDROID_PROJECT:-$ROOT/../sms-gateway-android}"
mkdir -p "$ROOT/downloads"

if [ -d "$ANDROID_PROJECT" ]; then
  echo "→ Building Android APK in $ANDROID_PROJECT"
  if [ -z "${JAVA_HOME:-}" ] && [ -d "/Applications/Android Studio.app/Contents/jbr/Contents/Home" ]; then
    export JAVA_HOME="/Applications/Android Studio.app/Contents/jbr/Contents/Home"
  fi
  (cd "$ANDROID_PROJECT" && ./gradlew assembleRelease --console=plain -q)
  cp "$ANDROID_PROJECT/app/build/outputs/apk/release/app-release.apk" "$ROOT/downloads/sms-gateway.apk"
  VC=$(grep -E '^\s*versionCode' "$ANDROID_PROJECT/app/build.gradle" | grep -oE '[0-9]+' | head -1)
  VN=$(grep -E '^\s*versionName' "$ANDROID_PROJECT/app/build.gradle" | sed -E 's/.*"(.*)".*/\1/' | head -1)
  printf '{"version_code": %s, "version_name": "%s"}\n' "$VC" "$VN" > "$ROOT/downloads/app-info.json"
  echo "  APK v$VN ($VC) → downloads/sms-gateway.apk"
else
  echo "! Android project not found at $ANDROID_PROJECT — skipping APK (set ANDROID_PROJECT=...)"
fi

echo "→ Building Windows USB installer"
"$ROOT/installer/build.sh"
