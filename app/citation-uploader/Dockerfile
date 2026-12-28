FROM python:3.12-slim
ARG PIP_INDEX_URL
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY upload.py .
COPY documents/ /documents/
CMD ["python", "upload.py", "/documents"]
