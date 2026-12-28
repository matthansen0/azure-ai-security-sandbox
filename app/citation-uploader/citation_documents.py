from pathlib import Path


def document_files(root: Path) -> list[Path]:
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"Document directory must be a real directory: {root}")
    files = []
    names: set[str] = set()
    for path in sorted(root.rglob("*")):
        if path.name.endswith(".md5") or any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.is_symlink():
            raise ValueError(f"Document is a symbolic link: {path}")
        if not path.is_file():
            continue
        if path.name in names:
            raise ValueError(f"Duplicate document name: {path.name}")
        names.add(path.name)
        files.append(path)
    if not files:
        raise ValueError(f"No documents found in {root}")
    return files
