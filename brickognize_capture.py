import io
import os
import sys
import re
import json
import time
import tempfile
import webbrowser
from dataclasses import dataclass
from typing import Any, Dict, Optional, List

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageTk
import mss
import tkinter as tk
from tkinter import ttk, messagebox


# ============================================================
# Configuration
# ============================================================

BRICKOGNIZE_ENDPOINT = "https://api.brickognize.com/predict/figs/"

CACHE_DIR = os.path.join(tempfile.gettempdir(), "brickognize_capture_cache")
PRICE_CACHE_FILE = os.path.join(CACHE_DIR, "brickeconomy_prices.json")

PRICE_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 jours

# Pour éviter de faire trop de requêtes BrickEconomy d'un coup.
# Mets None si tu veux tenter le prix pour tous les résultats.
MAX_PRICE_RESULTS = 10


# ============================================================
# Modèles
# ============================================================

@dataclass
class Selection:
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def left(self) -> int:
        return min(self.x1, self.x2)

    @property
    def top(self) -> int:
        return min(self.y1, self.y2)

    @property
    def right(self) -> int:
        return max(self.x1, self.x2)

    @property
    def bottom(self) -> int:
        return max(self.y1, self.y2)

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def is_valid(self) -> bool:
        return self.width > 10 and self.height > 10


# ============================================================
# Cache / fichiers temporaires
# ============================================================

def ensure_cache_dir() -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)


def capture_selection(selection: Selection, screenshot_image: Image.Image) -> str:
    ensure_cache_dir()

    filename = f"brickognize_capture_{int(time.time())}.png"
    filepath = os.path.join(CACHE_DIR, filename)

    cropped = screenshot_image.crop(
        (
            selection.left,
            selection.top,
            selection.right,
            selection.bottom,
        )
    )

    cropped.save(filepath, "PNG")
    return filepath


# ============================================================
# API Brickognize
# ============================================================

def call_brickognize_api(image_path: str) -> Dict[str, Any]:
    with open(image_path, "rb") as image_file:
        files = {
            "query_image": (
                os.path.basename(image_path),
                image_file,
                "image/png",
            )
        }

        response = requests.post(
            BRICKOGNIZE_ENDPOINT,
            files=files,
            timeout=45,
        )

    if response.status_code != 200:
        raise RuntimeError(
            f"Erreur API Brickognize {response.status_code}: {response.text}"
        )

    return response.json()


def format_score(score: Optional[float]) -> str:
    if score is None:
        return "N/A"
    return f"{score * 100:.1f}%"


# ============================================================
# BrickEconomy : extraction ID + prix estimé
# ============================================================

def load_price_cache() -> Dict[str, Any]:
    ensure_cache_dir()

    if not os.path.exists(PRICE_CACHE_FILE):
        return {}

    try:
        with open(PRICE_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_price_cache(cache: Dict[str, Any]) -> None:
    ensure_cache_dir()

    with open(PRICE_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def extract_minifig_id_from_text(text: str) -> Optional[str]:
    """
    Extrait un identifiant BrickLink/BrickEconomy de minifig.

    Exemples :
    - sw0944
    - lor001
    - hp123
    - njo456
    - colsh01
    - sh005
    - cas001

    On évite volontairement de bloquer sur le préfixe 'sw',
    car il ne concerne que LEGO Star Wars.
    """

    # Cas le plus fiable : URL BrickLink/BrickEconomy contenant /minifig/<id>
    url_match = re.search(
        r"/minifig/([a-z]{2,10}\d{1,5}[a-z]?)",
        text,
        flags=re.IGNORECASE,
    )
    if url_match:
        return url_match.group(1).lower()

    # Cas général : identifiant type sw0944, lor001, hp123, njo456, sh005...
    generic_match = re.search(
        r"\b([a-z]{2,10}\d{1,5}[a-z]?)\b",
        text,
        flags=re.IGNORECASE,
    )
    if generic_match:
        return generic_match.group(1).lower()

    return None


def extract_minifig_id_from_item(item: Dict[str, Any]) -> Optional[str]:
    """
    Essaie d'extraire l'identifiant BrickLink/BrickEconomy de la minifig.
    L'ID est généralement identique entre BrickLink et BrickEconomy.
    """

    candidates: List[str] = []

    for key in ["id", "name", "category", "type"]:
        value = item.get(key)
        if isinstance(value, str):
            candidates.append(value)

    external_sites = item.get("external_sites", [])
    if isinstance(external_sites, list):
        for site in external_sites:
            if not isinstance(site, dict):
                continue

            for key in ["name", "url"]:
                value = site.get(key)
                if isinstance(value, str):
                    candidates.append(value)

    joined = " ".join(candidates)

    return extract_minifig_id_from_text(joined)

def normalize_price_text(price: str) -> str:
    return price.replace(" ", "").replace("\xa0", "")


def parse_brickeconomy_price_from_html(html: str) -> Dict[str, Optional[str]]:
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n", strip=True)

    value = None
    lowest_price = None
    highest_price = None

    # Cas fréquent :
    # Minifig Pricing
    # Value
    # €43.10
    value_patterns = [
        r"Minifig Pricing\s+Value\s+([€$£]\s?\d+(?:[.,]\d{2})?)",
        r"\bValue\s+([€$£]\s?\d+(?:[.,]\d{2})?)",
        r"Estimated Value\s+([€$£]\s?\d+(?:[.,]\d{2})?)",
    ]

    for pattern in value_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            value = normalize_price_text(match.group(1))
            break

    lowest_match = re.search(
        r"Lowest price\s+([€$£]\s?\d+(?:[.,]\d{2})?)",
        text,
        flags=re.IGNORECASE,
    )
    if lowest_match:
        lowest_price = normalize_price_text(lowest_match.group(1))

    highest_match = re.search(
        r"Highest price\s+([€$£]\s?\d+(?:[.,]\d{2})?)",
        text,
        flags=re.IGNORECASE,
    )
    if highest_match:
        highest_price = normalize_price_text(highest_match.group(1))

    return {
        "value": value,
        "lowest_price": lowest_price,
        "highest_price": highest_price,
    }


def get_brickeconomy_price(minifig_id: str) -> Dict[str, Optional[str]]:
    """
    Récupère une estimation BrickEconomy depuis la page publique.
    Utilise un cache local pour éviter de requêter BrickEconomy à chaque scan.

    L'identifiant est l'ID catalogue de la minifig :
    - sw0944
    - lor001
    - hp123
    - njo456
    etc.
    """

    minifig_id = minifig_id.lower()

    cache = load_price_cache()
    cache_key = minifig_id
    now = time.time()

    cached = cache.get(cache_key)
    if cached and now - cached.get("timestamp", 0) < PRICE_CACHE_TTL_SECONDS:
        return cached["data"]

    url = f"https://www.brickeconomy.com/minifig/{minifig_id}"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/135.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
    }

    try:
        response = requests.get(url, headers=headers, timeout=20)
        response.raise_for_status()
    except Exception:
        return {
            "minifig_id": minifig_id,
            "url": url,
            "value": None,
            "lowest_price": None,
            "highest_price": None,
            "error": "page_unreachable",
        }

    parsed = parse_brickeconomy_price_from_html(response.text)

    data = {
        "minifig_id": minifig_id,
        "url": url,
        "value": parsed.get("value"),
        "lowest_price": parsed.get("lowest_price"),
        "highest_price": parsed.get("highest_price"),
        "error": None if parsed.get("value") else "price_not_found",
    }

    cache[cache_key] = {
        "timestamp": now,
        "data": data,
    }
    save_price_cache(cache)

    return data


# ============================================================
# Fenêtre de sélection écran
# ============================================================

class ScreenSelector:
    def __init__(self, parent: tk.Tk):
        self.parent = parent
        self.selection: Optional[Selection] = None
        self.start_x = 0
        self.start_y = 0
        self.screenshot_image: Optional[Image.Image] = None

        # S'assurer que le menu / les résultats ont disparu avant la capture.
        self.parent.withdraw()
        self.parent.update_idletasks()
        self.parent.update()
        time.sleep(0.25)

        with mss.mss() as sct:
            # Écran principal.
            # Si tu veux capturer tous les écrans, tu peux remplacer par sct.monitors[0].
            monitor = sct.monitors[1]

            self.monitor_left = monitor["left"]
            self.monitor_top = monitor["top"]
            self.monitor_width = monitor["width"]
            self.monitor_height = monitor["height"]

            screenshot = sct.grab(monitor)
            self.screenshot_image = Image.frombytes(
                "RGB",
                screenshot.size,
                screenshot.rgb,
            )

        # Important : ne pas créer un deuxième tk.Tk()
        self.root = tk.Toplevel(self.parent)
        self.root.title("Sélection Brickognize")
        self.root.attributes("-topmost", True)
        self.root.geometry(
            f"{self.monitor_width}x{self.monitor_height}"
            f"+{self.monitor_left}+{self.monitor_top}"
        )

        self.root.focus_force()

        self.canvas = tk.Canvas(
            self.root,
            cursor="cross",
            highlightthickness=0,
            width=self.monitor_width,
            height=self.monitor_height,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self.tk_screenshot = ImageTk.PhotoImage(
            self.screenshot_image,
            master=self.root,
        )

        self.canvas.create_image(
            0,
            0,
            image=self.tk_screenshot,
            anchor="nw",
        )

        self.rect_id = None

        instruction = (
            "Sélectionne la minifig à analyser avec la souris — "
            "Échap pour annuler"
        )

        self.canvas.create_text(
            20,
            20,
            text=instruction,
            fill="red",
            anchor="nw",
            font=("Arial", 16, "bold"),
        )

        self.canvas.bind("<ButtonPress-1>", self.on_mouse_down)
        self.canvas.bind("<B1-Motion>", self.on_mouse_move)
        self.canvas.bind("<ButtonRelease-1>", self.on_mouse_up)
        self.root.bind("<Escape>", self.cancel)

        self.root.grab_set()

    def on_mouse_down(self, event):
        self.start_x = event.x
        self.start_y = event.y

        if self.rect_id:
            self.canvas.delete(self.rect_id)

        self.rect_id = self.canvas.create_rectangle(
            self.start_x,
            self.start_y,
            self.start_x,
            self.start_y,
            outline="red",
            width=3,
        )

    def on_mouse_move(self, event):
        if self.rect_id:
            self.canvas.coords(
                self.rect_id,
                self.start_x,
                self.start_y,
                event.x,
                event.y,
            )

    def on_mouse_up(self, event):
        self.selection = Selection(
            x1=self.start_x,
            y1=self.start_y,
            x2=event.x,
            y2=event.y,
        )

        try:
            self.root.grab_release()
        except Exception:
            pass

        self.root.destroy()

    def cancel(self, _event=None):
        self.selection = None

        try:
            self.root.grab_release()
        except Exception:
            pass

        self.root.destroy()

    def run(self) -> tuple[Optional[Selection], Optional[Image.Image]]:
        self.parent.wait_window(self.root)
        return self.selection, self.screenshot_image


# ============================================================
# Menu principal
# ============================================================

class MainMenu:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Brickognize Capture")
        self.root.geometry("460x250")
        self.root.resizable(False, False)

        self.build_ui()

    def build_ui(self):
        main = ttk.Frame(self.root, padding=20)
        main.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            main,
            text="Brickognize Capture",
            font=("Arial", 18, "bold"),
        ).pack(pady=(0, 12))

        ttk.Label(
            main,
            text=(
                "Prépare ta fenêtre Vinted, eBay, BrickLink, etc.\n"
                "Puis clique sur le bouton pour sélectionner une minifig.\n\n"
                "Les prix BrickEconomy sont récupérés avec cache local."
            ),
            justify="center",
        ).pack(pady=(0, 20))

        ttk.Button(
            main,
            text="Nouvelle capture",
            command=self.start_capture,
        ).pack(ipadx=12, ipady=6)

        ttk.Button(
            main,
            text="Quitter",
            command=self.root.destroy,
        ).pack(pady=(12, 0))

    def start_capture(self):
        self.root.withdraw()
        self.root.after(300, self.run_capture_flow)

    def run_capture_flow(self):
        try:
            selector = ScreenSelector(self.root)
            selection, screenshot_image = selector.run()

            if selection is None or screenshot_image is None:
                self.show()
                return

            if not selection.is_valid():
                messagebox.showwarning(
                    "Sélection invalide",
                    "La zone sélectionnée est trop petite.",
                    parent=self.root,
                )
                self.show()
                return

            image_path = capture_selection(selection, screenshot_image)
            results = call_brickognize_api(image_path)

            ResultsWindow(
                image_path=image_path,
                results=results,
                main_menu=self,
            )

        except Exception as exc:
            self.show()
            messagebox.showerror("Erreur", str(exc), parent=self.root)
            raise

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def run(self):
        self.root.mainloop()


# ============================================================
# Fenêtre de résultats
# ============================================================

class ResultsWindow:
    def __init__(
        self,
        image_path: str,
        results: Dict[str, Any],
        main_menu: MainMenu,
    ):
        self.image_path = image_path
        self.results = results
        self.main_menu = main_menu
        self.thumbnail_refs = []

        self.root = tk.Toplevel(self.main_menu.root)
        self.root.title("Résultats Brickognize")
        self.root.geometry("1100x760")

        self.root.protocol("WM_DELETE_WINDOW", self.back_to_menu)

        self.build_ui()

    def build_ui(self):
        main = ttk.Frame(self.root, padding=12)
        main.pack(fill=tk.BOTH, expand=True)

        top_frame = ttk.Frame(main)
        top_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(
            top_frame,
            text="Résultats Brickognize",
            font=("Arial", 18, "bold"),
        ).pack(side=tk.LEFT)

        ttk.Button(
            top_frame,
            text="Nouvelle capture",
            command=self.new_capture,
        ).pack(side=tk.RIGHT, padx=5)

        ttk.Button(
            top_frame,
            text="Retour au menu",
            command=self.back_to_menu,
        ).pack(side=tk.RIGHT, padx=5)

        ttk.Button(
            top_frame,
            text="Ouvrir image capturée",
            command=lambda: self.open_file(self.image_path),
        ).pack(side=tk.RIGHT, padx=5)

        info = ttk.Frame(main)
        info.pack(fill=tk.X, pady=(0, 10))

        listing_id = self.results.get("listing_id", "N/A")
        ttk.Label(info, text=f"Listing ID : {listing_id}").pack(anchor="w")

        bbox = self.results.get("bounding_box")
        if isinstance(bbox, dict):
            bbox_score = bbox.get("score")
            left = bbox.get("left", 0)
            upper = bbox.get("upper", 0)
            right = bbox.get("right", 0)
            lower = bbox.get("lower", 0)

            bbox_text = (
                f"Détection : score {format_score(bbox_score)} — "
                f"zone ({left:.0f}, {upper:.0f}) → ({right:.0f}, {lower:.0f})"
            )
            ttk.Label(info, text=bbox_text).pack(anchor="w")

        content = ttk.Frame(main)
        content.pack(fill=tk.BOTH, expand=True)

        preview_frame = ttk.LabelFrame(content, text="Capture")
        preview_frame.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 12))

        self.add_local_preview(preview_frame)

        results_frame = ttk.LabelFrame(content, text="Candidats")
        results_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        self.add_results_list(results_frame)

    def add_local_preview(self, parent):
        image = Image.open(self.image_path)
        image.thumbnail((320, 520))

        photo = ImageTk.PhotoImage(image, master=self.root)
        self.thumbnail_refs.append(photo)

        label = ttk.Label(parent, image=photo)
        label.pack(padx=10, pady=10)

        ttk.Label(
            parent,
            text=os.path.basename(self.image_path),
            wraplength=300,
        ).pack(padx=10, pady=(0, 10))

    def add_results_list(self, parent):
        canvas = tk.Canvas(parent)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scrollable = ttk.Frame(canvas)

        scrollable.bind(
            "<Configure>",
            lambda _event: canvas.configure(scrollregion=canvas.bbox("all")),
        )

        canvas_window = canvas.create_window((0, 0), window=scrollable, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        def resize_scrollable(event):
            canvas.itemconfig(canvas_window, width=event.width)

        canvas.bind("<Configure>", resize_scrollable)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        items = self.results.get("items", [])

        if not items:
            ttk.Label(scrollable, text="Aucun résultat trouvé.").pack(padx=10, pady=10)
            return

        for index, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            self.add_result_card(scrollable, index, item)

    def add_result_card(self, parent, index: int, item: Dict[str, Any]):
        card = ttk.Frame(parent, padding=10, relief=tk.RIDGE)
        card.pack(fill=tk.X, padx=8, pady=6)

        left = ttk.Frame(card)
        left.pack(side=tk.LEFT, padx=(0, 12))

        img_url = item.get("img_url")
        if img_url:
            photo = self.download_thumbnail(img_url)
            if photo:
                img_label = ttk.Label(left, image=photo)
                img_label.pack()
                self.thumbnail_refs.append(photo)

        right = ttk.Frame(card)
        right.pack(side=tk.LEFT, fill=tk.X, expand=True)

        item_id = item.get("id", "N/A")
        name = item.get("name", "N/A")
        score = format_score(item.get("score"))
        item_type = item.get("type", "N/A")
        category = item.get("category") or "N/A"

        minifig_id = extract_minifig_id_from_item(item)

        should_fetch_price = (
            minifig_id is not None
            and (MAX_PRICE_RESULTS is None or index <= MAX_PRICE_RESULTS)
        )

        price_data = get_brickeconomy_price(minifig_id) if should_fetch_price else None


        title = f"#{index} — {name}"
        ttk.Label(right, text=title, font=("Arial", 12, "bold")).pack(anchor="w")

        ttk.Label(right, text=f"ID Brickognize : {item_id}").pack(anchor="w")

        if minifig_id:
            ttk.Label(right, text=f"ID BrickLink / BrickEconomy détecté : {minifig_id}").pack(anchor="w")
        else:
            ttk.Label(right, text="ID BrickLink / BrickEconomy : non détecté").pack(anchor="w")

        ttk.Label(
            right,
            text=f"Type : {item_type} | Catégorie : {category} | Score : {score}",
        ).pack(anchor="w")

        if minifig_id and price_data:
            if price_data.get("value"):
                price_text = f"Estimation BrickEconomy : {price_data['value']}"

                if price_data.get("lowest_price") or price_data.get("highest_price"):
                    price_text += (
                        f" | Fourchette : "
                        f"{price_data.get('lowest_price') or '?'}"
                        f" - "
                        f"{price_data.get('highest_price') or '?'}"
                    )

                ttk.Label(right, text=price_text).pack(anchor="w")
            else:
                ttk.Label(
                    right,
                    text=f"BrickEconomy : prix introuvable pour {minifig_id}",
                ).pack(anchor="w")
        elif minifig_id and not price_data:
            ttk.Label(
                right,
                text=(
                    f"BrickEconomy : prix non récupéré pour {minifig_id} "
                    f"(limite locale MAX_PRICE_RESULTS={MAX_PRICE_RESULTS})"
                ),
            ).pack(anchor="w")
        else:
            ttk.Label(
                right,
                text="BrickEconomy : impossible sans ID swXXXX",
            ).pack(anchor="w")

        links_frame = ttk.Frame(right)
        links_frame.pack(anchor="w", pady=(8, 0))

        external_sites = item.get("external_sites", [])
        if isinstance(external_sites, list):
            for site in external_sites:
                if not isinstance(site, dict):
                    continue

                site_name = site.get("name", "Lien")
                site_url = site.get("url")

                if site_url:
                    ttk.Button(
                        links_frame,
                        text=f"Ouvrir {site_name}",
                        command=lambda url=site_url: webbrowser.open(url),
                    ).pack(side=tk.LEFT, padx=(0, 6))

        if price_data and price_data.get("url"):
            ttk.Button(
                links_frame,
                text="Ouvrir BrickEconomy",
                command=lambda url=price_data["url"]: webbrowser.open(url),
            ).pack(side=tk.LEFT, padx=(0, 6))
        elif minifig_id:
            be_url = f"https://www.brickeconomy.com/minifig/{minifig_id}"
            ttk.Button(
                links_frame,
                text="Ouvrir BrickEconomy",
                command=lambda url=be_url: webbrowser.open(url),
            ).pack(side=tk.LEFT, padx=(0, 6))

    def download_thumbnail(self, url: str) -> Optional[ImageTk.PhotoImage]:
        try:
            response = requests.get(url, timeout=15)
            response.raise_for_status()

            image = Image.open(io.BytesIO(response.content))
            image.thumbnail((120, 120))

            return ImageTk.PhotoImage(image, master=self.root)
        except Exception:
            return None

    def open_file(self, path: str):
        if sys.platform.startswith("linux"):
            os.system(f'xdg-open "{path}"')
        elif sys.platform == "darwin":
            os.system(f'open "{path}"')
        elif sys.platform == "win32":
            os.startfile(path)

    def new_capture(self):
        self.root.destroy()
        self.main_menu.start_capture()

    def back_to_menu(self):
        self.root.destroy()
        self.main_menu.show()


# ============================================================
# Entrée programme
# ============================================================

def main():
    ensure_cache_dir()
    app = MainMenu()
    app.run()


if __name__ == "__main__":
    main()