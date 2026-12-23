from cryptography.fernet import Fernet, MultiFernet

from rotate_encryption_key import rotate_column


def test_rotate_column_moves_values_to_new_key():
    old, new = Fernet(Fernet.generate_key()), Fernet(Fernet.generate_key())
    values = [old.encrypt(b"Alice").decode(), "", "legacy plain text", new.encrypt(b"Bob").decode()]

    out, rotated, unreadable = rotate_column(values, MultiFernet([new, old]))

    assert (rotated, unreadable) == (2, 1)
    assert new.decrypt(out[0].encode()) == b"Alice"
    assert out[1] == ""
    assert out[2] == "legacy plain text"
    assert new.decrypt(out[3].encode()) == b"Bob"
