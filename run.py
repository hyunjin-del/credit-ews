"""사이트를 실행하는 파일입니다.

- 내 컴퓨터·Codespace: 터미널에서 `python run.py` → http://127.0.0.1:8000
- 배포 서버(Render): gunicorn이 이 파일의 `app`을 불러 실행합니다(render.yaml 참고).

포트 번호는 환경변수 PORT로 바꿀 수 있습니다. 예) PORT=8001 python run.py
"""
import os

from app import create_app

app = create_app()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    mode = "데모 모드(가상 데이터)" if app.config["DEMO_MODE"] else "실제 DART 데이터 모드"
    print(f"\n  기업 여신 조기경보 대시보드 — {mode}")
    print(f"  브라우저에서 http://127.0.0.1:{port} 을 여세요. 끄려면 Ctrl+C\n")
    app.run(debug=True, port=port)
