FROM python:3.12-slim
WORKDIR /app
COPY influx.py collectors.py main.py ./
ENV PYTHONUNBUFFERED=1
CMD ["python", "-u", "main.py"]
