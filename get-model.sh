#!/bin/sh
# Download Google's MediaPipe hand landmark model and check it.
set -eu
cd "$(dirname "$0")"
mkdir -p models
curl -fL -o models/hand_landmarker.task.part \
  https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task
echo "fbc2a30080c3c557093b5ddfc334698132eb341044ccee322ccf8bcf3607cde1  models/hand_landmarker.task.part" | sha256sum -c -
mv models/hand_landmarker.task.part models/hand_landmarker.task
