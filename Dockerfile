FROM python:3.12-slim
WORKDIR /app
COPY servidor.py .
ENV PORT=8765
EXPOSE 8765
CMD ["python3", "servidor.py"]
