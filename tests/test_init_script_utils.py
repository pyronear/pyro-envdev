import importlib.util
import io
import zipfile
from pathlib import Path

UTILS_PATH = (
    Path(__file__).resolve().parent.parent / "containers" / "init_script" / "utils.py"
)
spec = importlib.util.spec_from_file_location("init_script_utils", UTILS_PATH)
init_utils = importlib.util.module_from_spec(spec)
spec.loader.exec_module(init_utils)


class FakeResponse:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        pass


def flat_zip(*names):
    """A zip with the images at its root, like last_image_cameras.zip."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, b"jpeg bytes")
    return buffer.getvalue()


def test_images_land_in_the_sample_folder(tmp_path, monkeypatch):
    content = flat_zip("11-a.jpg", "17-b.jpg")
    monkeypatch.setattr(
        init_utils.requests, "get", lambda url, timeout: FakeResponse(content)
    )

    init_utils.download_images_if_needed(
        str(tmp_path), "last_image_cameras", "http://x/last_image_cameras.zip"
    )

    target = tmp_path / "last_image_cameras"
    assert sorted(p.name for p in target.glob("*.jpg")) == ["11-a.jpg", "17-b.jpg"]
    assert not list(tmp_path.glob("*.jpg"))


def test_existing_folder_skips_the_download(tmp_path, monkeypatch):
    (tmp_path / "last_image_cameras").mkdir()

    def no_download(url, timeout):
        raise AssertionError("the images should not be downloaded again")

    monkeypatch.setattr(init_utils.requests, "get", no_download)

    init_utils.download_images_if_needed(
        str(tmp_path), "last_image_cameras", "http://x/last_image_cameras.zip"
    )
