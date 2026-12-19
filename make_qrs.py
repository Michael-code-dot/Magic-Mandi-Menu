"""DEBASA QR - table sticker maker (works for any hotel).

Run:  python make_qrs.py
It asks for the hotel's short name (slug), its display name and the number of tables,
then saves one PNG per table in a folder named after the hotel.

Needs:  pip install qrcode pillow   (you already have these)
"""
import os
import re
import qrcode
from PIL import Image, ImageDraw, ImageFont

# The redirect page on GitHub. NEVER rename or delete that repo.
BASE_URL = "https://michael-code-dot.github.io/hotel-qr-redirect/"
CANVAS_W = 600
QR_SIZE = 490


def load_font(size):
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except IOError:
            continue
    return ImageFont.load_default()


def table_url(slug, table_num):
    # Magic Mandi (main menu) has no slug: ?table=5
    # Other hotels: ?r=hotel-slug&table=5
    if slug:
        return "%s?r=%s&table=%d" % (BASE_URL, slug, table_num)
    return "%s?table=%d" % (BASE_URL, table_num)


def make_sticker(url, label, table_num, show_name):
    height = CANVAS_W + (50 if show_name else 0)
    img = Image.new("RGB", (CANVAS_W, height), "#FFFFFF")
    draw = ImageDraw.Draw(img)

    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H,
                       box_size=10, border=0)
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#000000", back_color="#FFFFFF").convert("RGB")
    qr_img = qr_img.resize((QR_SIZE, QR_SIZE), Image.Resampling.NEAREST)  # NEAREST keeps edges sharp
    top = 20
    img.paste(qr_img, ((CANVAS_W - QR_SIZE) // 2, top))

    y = top + QR_SIZE + 35
    draw.text((CANVAS_W // 2, y), "SCAN MENU", fill="#000000", font=load_font(50), anchor="mm")
    y += 48
    draw.text((CANVAS_W // 2, y), "TABLE %d" % table_num, fill="#000000", font=load_font(34), anchor="mm")
    if show_name and label:
        draw.text((CANVAS_W // 2, y + 44), label[:34], fill="#555555", font=load_font(26), anchor="mm")
    return img


def main():
    print("DEBASA QR sticker maker\n")
    label = input("Hotel name to show on the sticker (Enter to skip): ").strip()
    slug = input("Hotel short name / slug (Enter for the main Magic Mandi menu): ").strip().lower()
    if slug and not re.fullmatch(r"[a-z0-9_-]+", slug):
        raise SystemExit("The short name can only have letters, numbers, - and _. Try again.")
    count = int(input("How many tables? ").strip())
    folder = "qrs_" + (slug or "magic_mandi")
    os.makedirs(folder, exist_ok=True)
    for n in range(1, count + 1):
        url = table_url(slug, n)
        make_sticker(url, label, n, bool(label)).save(os.path.join(folder, "Table_%d.png" % n), "PNG")
    print("\nDone! %d stickers saved in the folder '%s'." % (count, folder))
    print("Example link on table 1:", table_url(slug, 1))
    print("Scan one with your phone before you print.")


if __name__ == "__main__":
    main()