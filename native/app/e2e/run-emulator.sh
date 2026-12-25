#!/usr/bin/env bash
# 啟動一台 Android 模擬器，跑完給它的指令就關掉：run-emulator.sh <指令...>
set -euo pipefail

image="system-images;android-35;google_apis;x86_64"
sdkmanager=$(find "$ANDROID_HOME/cmdline-tools" -name sdkmanager -path '*bin*' | sort | tail -1)
tools=$(dirname "$sdkmanager")
# 建立與啟動用的預設位置可能不同，指定同一個。
export ANDROID_AVD_HOME=$(mktemp -d)
export PATH="$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$tools:$PATH"

(yes || true) | sdkmanager --licenses >/dev/null
sdkmanager --install platform-tools emulator "$image" >/dev/null
echo no | avdmanager create avd --force --name vman --package "$image" --device pixel_7 >/dev/null

emulator -accel-check
emulator -avd vman -no-window -no-audio -no-boot-anim -no-snapshot -gpu swiftshader_indirect >/tmp/emulator.log 2>&1 &
trap 'adb emu kill >/dev/null 2>&1 || true; tail -20 /tmp/emulator.log' EXIT
timeout 300 adb wait-for-device shell 'while [ "$(getprop sys.boot_completed)" != 1 ]; do sleep 1; done'
for scale in window_animation_scale transition_animation_scale animator_duration_scale; do
  adb shell settings put global "$scale" 0
done
# 模擬器自己的程式沒回應時會跳視窗，擋住測試的點擊。
adb shell settings put global hide_error_dialogs 1
adb shell input keyevent 82

"$@"
