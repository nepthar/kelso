from kelso.jobs.job import Job, logger
from kelso.lib.image_check import check_images
from kelso.lib.kelso import KelsoCtx


class ImageCheckJob(Job):
  name = "image-check"
  description = "Check the loaded apps' images for newer builds"
  quiet_on_schedule = True
  own_thread = True

  def run(self, ctx: KelsoCtx) -> None:
    found = check_images(ctx)
    if not found:
      logger.info("No app has an image with a newer build.")
    for app, images in found.items():
      logger.info("%s has a newer build of %s", app, ", ".join(images))
