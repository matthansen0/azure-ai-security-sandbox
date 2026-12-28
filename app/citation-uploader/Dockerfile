FROM python:3.12-slim
ARG PIP_INDEX_URL
ARG CITATION_UPLOAD_ID
LABEL com.azure-ai-security-sandbox.upload-id=$CITATION_UPLOAD_ID
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY upload.py citation_documents.py citation_search.py ./
COPY documents/ /documents/
CMD ["python", "upload.py", "/documents"]
