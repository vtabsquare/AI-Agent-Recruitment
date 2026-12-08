FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr antiword && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-ocr.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-ocr.txt
COPY . .
RUN useradd -m agent && chown -R agent /app
USER agent
ENV AUTO_INSTALL_DEPS=false
CMD ["python", "run.py"]
