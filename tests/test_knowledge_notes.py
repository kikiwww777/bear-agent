from concurrent.futures import ThreadPoolExecutor
import pytest
from backend.privacy.virtual_paths import VirtualPathRegistry
from backend.services.knowledge_notes import KnowledgeNotes


@pytest.fixture
def notes(tmp_path):
    target = tmp_path/"samples"
    target.mkdir()
    file = target/"example.txt"
    file.write_text("sample")
    registry = VirtualPathRegistry()
    registry.grant_root("s", str(target))
    ref = registry.register_path("s", str(file), "file")
    return KnowledgeNotes(tmp_path/"private"/"notes.db", registry), ref, file


def test_retries_conflicts_and_privacy(notes):
    store,ref,file = notes
    origin = ("s","turn","message","call")
    added = store.write(origin,"add",ref,"实习演示")
    assert store.write(origin,"add",ref,"实习演示")==added
    with pytest.raises(ValueError,match="request_mismatch"):
        store.write(origin,"add",ref,"另一用途")
    entry = added["entry_id"]
    assert store.read("other",entry)=={"status":"unavailable"}
    def edit(i):
        return store.write(("s","turn","msg",str(i)),"update",text=f"归档{i}",entry_id=entry,expected_revision=1)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(r["status"] for r in pool.map(edit,[1,2]))==["conflict","updated"]
    assert not store.search("s","实习演示",10)
    file.rename(file.with_suffix(".old"))
    file.write_text("replacement")
    assert store.read("s",entry)["location"]=="needs_verification"
    assert "subject_ref" not in store.read("s",entry)
    removed = store.write(("s","turn","msg","del"),"remove",entry_id=entry,expected_revision=2)
    assert removed["revision"]==3
    assert file.read_text()=="replacement"
    assert not store.search("s","归档",5)


@pytest.mark.parametrize("text",["","C:\\Users\\example","/home/private","/vfs/d/unknown","token=example"])
def test_invalid_note(notes,text):
    store,ref,_ = notes
    with pytest.raises(ValueError):
        store.write(("s","turn","message","call"),"add",ref,text)
    assert not store.search("s","example",5)
