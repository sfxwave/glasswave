# For directories that start the server to list and check its tools.
# To use a phone, install GlassWave on your computer instead: see SETUP.md.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md LICENSE /app/
COPY src /app/src
RUN pip install --no-cache-dir /app && useradd --create-home app
USER app
ENTRYPOINT ["glasswave", "mcp"]
