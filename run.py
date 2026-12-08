"""사이트를 실행하는 파일입니다.

터미널에서 `python run.py` 를 입력하면 http://127.0.0.1:5000 에서 사이트가 열립니다.
"""
from app import create_app

app = create_app()

if __name__ == "__main__":
    mode = "데모 모드(가상 데이터)" if app.config["DEMO_MODE"] else "실제 DART 데이터 모드"
    print(f"\n  기업 여신 조기경보 대시보드 — {mode}")
    print("  브라우저에서 http://127.0.0.1:5000 을 여세요. 끄려면 Ctrl+C\n")
    app.run(debug=True, port=5000)
