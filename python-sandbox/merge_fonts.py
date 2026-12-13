import argparse
import os
import sys
import tempfile
import traceback
from fontTools.merge import Merger
from fontTools.ttLib import TTCollection, TTFont
from fontTools.ttLib.scaleUpem import scale_upem

_FS_STYLE_MASK = 0x0001 | 0x0020 | 0x0040 | 0x0200  # ITALIC | BOLD | REGULAR | OBLIQUE
_FS_BOLD = 0x0020
_FS_REGULAR = 0x0040
_MAC_STYLE_MASK = 0x0001 | 0x0002  # Bold | Italic
_MAC_BOLD = 0x0001
_NAME_IDS_TO_REPLACE = frozenset({1, 2, 3, 4, 6, 16, 17, 18, 21, 22, 25})


def _apply_weight_and_style(font: TTFont, weight: int) -> None:
    """Normalize OS/2 weight/selection flags and head.macStyle to match target weight."""
    is_bold = weight >= 600
    if "OS/2" in font:
        os2 = font["OS/2"]
        os2.usWeightClass = weight
        os2.fsSelection = (os2.fsSelection & ~_FS_STYLE_MASK) | (
            _FS_BOLD if is_bold else _FS_REGULAR
        )
    if "head" in font:
        head = font["head"]
        head.macStyle = (head.macStyle & ~_MAC_STYLE_MASK) | (
            _MAC_BOLD if is_bold else 0
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Merge multiple fonts into a single normalized TTF font."
    )

    def parse_name(value: str) -> str:
        value = value.strip()
        if not value or len(value) > 64 or any(not (" " <= char <= "~") for char in value):
            raise argparse.ArgumentTypeError(
                "must be 1 to 64 printable ASCII characters after trimming whitespace"
            )
        return value

    def parse_weight(value: str) -> int:
        try:
            weight = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("must be an integer from 1 to 1000") from exc
        if not 1 <= weight <= 1000:
            raise argparse.ArgumentTypeError("must be from 1 to 1000")
        return weight

    parser.add_argument(
        "--family",
        type=parse_name,
        default="SandboxFont",
        help="Target font family name (default: SandboxFont)",
    )
    parser.add_argument(
        "--subfamily",
        type=parse_name,
        default="Regular",
        help="Target font subfamily name (default: Regular)",
    )
    parser.add_argument(
        "--weight",
        type=parse_weight,
        default=400,
        help="Target OS/2 usWeightClass value, e.g. 400 or 700 (default: 400)",
    )
    parser.add_argument("output_path", help="Output merged TTF file path")
    parser.add_argument(
        "input_paths", nargs="+", help="Input font files (.ttf, .otf, .ttc)"
    )
    args = parser.parse_args(argv)
    if "\x00" in args.output_path or not args.output_path.endswith(".ttf"):
        parser.error("output_path must end with .ttf and must not contain a null byte")
    return args


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    output_path = args.output_path
    input_paths = args.input_paths
    family = args.family
    subfamily = args.subfamily
    weight = args.weight

    print(
        f"Input paths: {input_paths} "
        f"(family={family}, subfamily={subfamily}, weight={weight})"
    )

    with tempfile.TemporaryDirectory(prefix="merge_fonts_") as tmp_dir:
        # 1. Handle TrueType Collections (.ttc) by extracting to temporary .ttf files
        processed_paths: list[str] = []
        for i, path in enumerate(input_paths):
            if path.lower().endswith(".ttc"):
                print(f"Extracting font from collection {path}...")
                try:
                    ttc = TTCollection(path)
                    font = ttc[0]
                    temp_ttf = os.path.join(tmp_dir, f"temp_extracted_{i}.ttf")
                    font.save(temp_ttf)
                    processed_paths.append(temp_ttf)
                except Exception as e:
                    print(f"Error extracting from collection {path}: {e}")
                    sys.exit(1)
            else:
                processed_paths.append(path)

        # 2. Rescale and normalize all input fonts to the same UPEM (1000) and weight/style
        temp_scaled_paths: list[str] = []
        target_upem = 1000

        for i, path in enumerate(processed_paths):
            print(f"Loading and scaling {path} to {target_upem} UPEM...")
            font = None
            try:
                font = TTFont(path)
                print(
                    f"  sfntVersion: {repr(font.sfntVersion)}, Tables: {list(font.keys())}"
                )

                scale_upem(font, target_upem)

                if "OS/2" in font:
                    os2 = font["OS/2"]
                    os2.version = 4
                    defaults = {
                        "ulCodePageRange1": 0,
                        "ulCodePageRange2": 0,
                        "sxHeight": 0,
                        "sCapHeight": 0,
                        "usDefaultChar": 0,
                        "usBreakChar": 32,
                        "usMaxContext": 0,
                    }
                    for attr, default_val in defaults.items():
                        if not hasattr(os2, attr):
                            setattr(os2, attr, default_val)
                    for attr in ("usLowerOpticalPointSize", "usUpperOpticalPointSize"):
                        if hasattr(os2, attr):
                            delattr(os2, attr)

                # Normalize weight/style before merging so Regular fallback fonts (e.g. Symbola)
                # don't conflict with Bold Latin/CJK faces during Merger().merge().
                _apply_weight_and_style(font, weight)

                temp_path = os.path.join(tmp_dir, f"temp_scaled_{i}.ttf")
                font.save(temp_path)
                temp_scaled_paths.append(temp_path)
            except Exception as e:
                print(f"Error scaling font {path}: {e}")
                sys.exit(1)
            finally:
                if font is not None:
                    font.close()

        # 3. Find common tables and drop incompatible ones
        fonts: list[TTFont] = []
        try:
            print("Filtering incompatible tables...")
            fonts = [TTFont(p) for p in temp_scaled_paths]
            common_tables = set(fonts[0].keys())
            for font in fonts[1:]:
                common_tables.intersection_update(font.keys())

            print(f"Common tables: {common_tables}")

            for i, font in enumerate(fonts):
                for tag in list(font.keys()):
                    if tag not in common_tables:
                        print(
                            f"  Removing table {tag} from font {temp_scaled_paths[i]}"
                        )
                        del font[tag]
                font.save(temp_scaled_paths[i])
        except Exception as e:
            print(f"Error filtering tables: {e}")
            sys.exit(1)
        finally:
            for font in fonts:
                font.close()

        # 4. Merge the rescaled fonts and write target metadata
        merged_font = None
        try:
            print("Merging rescaled fonts...")
            merger = Merger()
            merged_font = merger.merge(temp_scaled_paths)

            _apply_weight_and_style(merged_font, weight)

            name_table = merged_font["name"]
            name_table.names = [
                r for r in name_table.names if r.nameID not in _NAME_IDS_TO_REPLACE
            ]

            full_name = f"{family} {subfamily}"
            ps_name = f"{family}-{subfamily}".replace(" ", "")
            unique_id = f"1.000;SANDBOX;{ps_name}"

            # Windows Unicode BMP (3, 1, 0x409) & Mac Roman (1, 0, 0)
            for platform_id, enc_id, lang_id in ((3, 1, 0x409), (1, 0, 0)):
                name_table.setName(family, 1, platform_id, enc_id, lang_id)
                name_table.setName(subfamily, 2, platform_id, enc_id, lang_id)
                name_table.setName(unique_id, 3, platform_id, enc_id, lang_id)
                name_table.setName(full_name, 4, platform_id, enc_id, lang_id)
                name_table.setName(ps_name, 6, platform_id, enc_id, lang_id)

            out_dir = os.path.dirname(output_path)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)

            merged_font.save(output_path)

            os2_out = merged_font["OS/2"] if "OS/2" in merged_font else None
            head_out = merged_font["head"] if "head" in merged_font else None
            print(
                f"Merged font successfully saved to {output_path}: "
                f"family={family!r}, subfamily={subfamily!r}, "
                f"usWeightClass={getattr(os2_out, 'usWeightClass', None)}, "
                f"fsSelection={hex(os2_out.fsSelection) if os2_out is not None else None}, "
                f"macStyle={hex(head_out.macStyle) if head_out is not None else None}"
            )
        except Exception as e:
            print(f"Error merging fonts: {e}")
            traceback.print_exc()
            sys.exit(1)
        finally:
            if merged_font is not None:
                merged_font.close()


if __name__ == "__main__":
    main()
