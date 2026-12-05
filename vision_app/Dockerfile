# Debian Python: OpenCV's prebuilt aarch64 wheels need glibc (HA's default Alpine base has musl).
FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir \
      "opencv-python-headless==4.13.0.92" "numpy==2.4.3" "aiohttp==3.11.18"

# Models from OpenCV's model zoo, checked against known SHA-256 sums.
ARG ZOO=https://github.com/opencv/opencv_zoo/raw/main/models
RUN mkdir /models && cd /models \
 && curl -fsSL -o object_detection_yolox_2022nov.onnx  $ZOO/object_detection_yolox/object_detection_yolox_2022nov.onnx \
 && curl -fsSL -o face_detection_yunet_2023mar.onnx    $ZOO/face_detection_yunet/face_detection_yunet_2023mar.onnx \
 && curl -fsSL -o face_recognition_sface_2021dec.onnx  $ZOO/face_recognition_sface/face_recognition_sface_2021dec.onnx \
 && printf '%s\n' \
    "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063  object_detection_yolox_2022nov.onnx" \
    "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4  face_detection_yunet_2023mar.onnx" \
    "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79  face_recognition_sface_2021dec.onnx" \
    | sha256sum -c -

COPY vision.py server.py /app/
WORKDIR /app
CMD ["python", "-u", "server.py"]
