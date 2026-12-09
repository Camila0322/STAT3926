#!/bin/bash
# Install Tesseract (OCR for scanned reports) in the background so the app starts straight away.
(apt-get update && apt-get install -y tesseract-ocr) > /tmp/tesseract_install.log 2>&1 &
python -m streamlit run app.py --server.port 8000 --server.address 0.0.0.0
