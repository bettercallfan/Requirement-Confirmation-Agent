#!/usr/bin/env bash
# Offline build, using the JDK and standard Android SDK tools only.
set -euo pipefail
cd "$(dirname "$0")"
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:?Set ANDROID_HOME to your Android SDK}}"
bt="${BUILD_TOOLS:-$sdk/build-tools/35.0.0}"
android="$sdk/platforms/android-35/android.jar"
[[ -x "$bt/aapt2" && -f "$android" ]] || { echo "Install platforms;android-35 and build-tools;35.0.0" >&2; exit 1; }
out=build
mkdir -p "$out"
work=$(mktemp -d "$out/tmp.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
mkdir "$work/classes"
"$bt/aapt2" compile --dir res -o "$work/res.zip"
"$bt/aapt2" link --manifest AndroidManifest.xml -I "$android" --java "$work" -o "$work/app.apk" "$work/res.zip"
javac -encoding UTF-8 -source 8 -target 8 -bootclasspath "$android:$bt/core-lambda-stubs.jar" -d "$work/classes" "$work"/org/rideassistant/dialog/R.java src/*.java
jar cf "$work/classes.jar" -C "$work/classes" .
"$bt/d8" --lib "$android" --min-api 26 --output "$work" "$work/classes.jar"
(cd "$work" && zip -q app.apk classes.dex)
"$bt/zipalign" -f -p 4 "$work/app.apk" "$work/aligned.apk"
# Local test signing only. Never store the key in the source tree.
ks="$HOME/.android/ride-dialog-debug.keystore"
if [[ ! -e "$ks" ]]; then
    (umask 077; mkdir -p "$(dirname "$ks")"
     keytool -genkeypair -keystore "$ks" -storepass android -keypass android -alias ride-dialog \
        -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=Ride Dialog Development")
fi
apk="$out/ride-dialog-debug.apk"
"$bt/apksigner" sign --ks "$ks" --ks-pass pass:android --out "$apk" "$work/aligned.apk"
"$bt/apksigner" verify "$apk"
echo "$PWD/$apk"
