from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError

from app.backtest_api import router as backtest_router
from app.screener import router as screener_router
from app.stocks import router as stocks_router

app = FastAPI(title="BeyondCandles API", version="0.2.0")
app.include_router(stocks_router)
app.include_router(screener_router)
app.include_router(backtest_router)


@app.exception_handler(OperationalError)
async def database_unavailable(request: Request, error: OperationalError):
    # Driver errors may contain credentials: expose only a fixed public message.
    return JSONResponse(
        status_code=503,
        content={"detail": "Database is temporarily unavailable."},
    )


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}
