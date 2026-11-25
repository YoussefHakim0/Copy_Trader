from fastapi import FastAPI

app = FastAPI(title="Trade Copier")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}