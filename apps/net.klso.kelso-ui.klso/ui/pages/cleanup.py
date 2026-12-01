from api import api
from fastapi import APIRouter
from web import PageDep

router = APIRouter()


@router.get("/host/cleanup")
def cleanup(page: PageDep, temp: bool = False):
  plan = api("/cleanup?temp=true" if temp else "/cleanup")
  return page.render("pages/cleanup.html", "Cleanup", temp=temp, **plan)
