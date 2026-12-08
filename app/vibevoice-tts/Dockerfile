FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ffmpeg \
    libsndfile1 \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
# Install PyTorch (CPU default; pass TORCH_INDEX_URL=https://download.pytorch.org/whl/cu124 for CUDA GPU), then VibeVoice from gdwallage/VibeVoice
RUN pip install --no-cache-dir torch --index-url ${TORCH_INDEX_URL} \
    && git clone --depth 1 https://github.com/gdwallage/VibeVoice.git /opt/vibevoice \
    && pip install --no-cache-dir -e /opt/vibevoice \
    && pip install --no-cache-dir fastapi uvicorn[standard] scipy numpy

COPY app/ /app/app/

ENV VIBEVOICE_MODEL=microsoft/VibeVoice-Realtime-0.5B \
    VIBEVOICE_VOICES_DIR=/opt/vibevoice/demo/voices/streaming_model \
    HF_HOME=/root/.cache/huggingface

EXPOSE 8881
CMD ["uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8881"]
