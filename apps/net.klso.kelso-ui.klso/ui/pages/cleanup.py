from api import api
from fastapi import APIRouter
from web import PageDep

router = APIRouter()


@router.get("/host/cleanup")
def unused(page: PageDep):
  return page.render("pages/cleanup.html", "Cleanup", **api("/cleanup"))


@router.get("/host/cleanup/temp")
def temp(page: PageDep):
  view = api("/cleanup/temp")
  stopped = [a for a in view["apps"] if not a["running"]]
  return page.render("pages/cleanup_temp.html", "Cleanup", stopped=len(stopped), **view)
