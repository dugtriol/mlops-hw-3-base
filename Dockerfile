FROM python:3.13.7-slim
WORKDIR /app
RUN pip install --no-cache-dir 'psycopg[binary]==3.2.10' typing-extensions==4.15.0
COPY *.py config.json ./
COPY data data
CMD ["python","api.py"]
