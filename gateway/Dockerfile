FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    fastapi==0.115.6 "uvicorn[standard]==0.30.6" openai==1.107.1 requests==2.32.3 python-multipart==0.0.20 pypinyin==0.53.0 Metaphone==0.6
COPY app.py /app/app.py
EXPOSE 9890
CMD ["python", "app.py"]
