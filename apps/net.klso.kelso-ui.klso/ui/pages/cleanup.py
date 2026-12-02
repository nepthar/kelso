from api import api
from fastapi import APIRouter
from web import PageDep

router = APIRouter()


@router.get("/host/cleanup")
def cleanup(page: PageDep):
  view = api("/cleanup")
  stopped = [a for a in view["temp"]["apps"] if not a["running"]]
  return page.render("pages/cleanup.html", "Cleanup", stopped=len(stopped), **view)
