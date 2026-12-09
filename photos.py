"""Accept up to ten optional photos and store compact, metadata-free copies."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

from io import BytesIO
import warnings

from PIL import Image, ImageOps

MAX_PHOTOS = 10
IMAGE_TYPES = ("JPEG", "PNG", "WEBP")


def read_photos(files):
    """An empty selection is valid. Ten is a maximum, never a minimum."""
    uploads = [upload for upload in files if upload.filename]
    if len(uploads) > MAX_PHOTOS:
        raise ValueError("You can add a maximum of 10 photos. Select 10 or fewer.")
    return [prepare_photo(upload) for upload in uploads]


def prepare_photo(upload):
    # Read the spooled upload stream directly rather than loading the full file
    # into another bytes object or imposing the old 4 MB per-photo ceiling.
    """Decode one allowed image, resize it and return a JPEG without metadata."""
    try:
        upload.stream.seek(0)
        with warnings.catch_warnings():
            # Retain Pillow's protection against malicious decompression bombs.
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(upload.stream, formats=IMAGE_TYPES) as original:
                # JPEG can decode at a reduced size, keeping camera photos cheaper
                # to process. Resize before copying or rotating the full image.
                original.draft("RGB", (1600, 1600))
                original.thumbnail((1600, 1600))
                photo = ImageOps.exif_transpose(original).convert("RGB")
                photo.info.clear()
                with BytesIO() as output:
                    photo.save(output, format="JPEG", quality=85)
                    return output.getvalue()
    except (
        OSError,
        SyntaxError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as error:
        raise ValueError(
            "This photo could not be read safely. Choose a valid JPEG, PNG or WebP picture."
        ) from error
