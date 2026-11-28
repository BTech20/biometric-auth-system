# Backend Dockerfile
FROM python:3.9-slim
ENV CACHE_BUST=2026-01-13-v2

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements - Updated Jan 2026 with gunicorn
COPY requirements.txt .

# Install Python dependencies. torch/torchvision come from the CPU-only index first
# (Railway has no GPU; the default CUDA wheels add ~2 GB to the image). The +cpu pin with
# --extra-index-url keeps the other dependencies on PyPI (the old pip in this image cannot
# install them from the PyTorch index).
RUN pip install --no-cache-dir torch==2.1.0+cpu torchvision==0.16.0+cpu --extra-index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir -r requirements.txt

# Copy source code
COPY . .

# Expose port
EXPOSE 5000

# Start the app with gunicorn
CMD sh -c "gunicorn --bind 0.0.0.0:${PORT:-5000} --workers 2 App:app"
