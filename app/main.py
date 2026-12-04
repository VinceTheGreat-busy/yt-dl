import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from app.routes.downloader import router as download_route

load_dotenv()

frontend = os.getenv("FRONTEND_URL")

app = FastAPI(
    title="Youtube Download API",
    telemetry={
        "tracing": False,
        "metrics": False,
        "logs": False,
    },
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[frontend],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def home():
    return {"Message": f"{frontend} is running"}


app.include_router(download_route)
