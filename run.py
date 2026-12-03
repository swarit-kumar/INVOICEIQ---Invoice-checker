"""Start the server:  python run.py   then open http://127.0.0.1:5000"""
import os
from backend.app import create_app

if __name__ == "__main__":
    app = create_app(allow_reset=os.environ.get("INVOICEIQ_ALLOW_RESET", "1") == "1")
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), threaded=True)
