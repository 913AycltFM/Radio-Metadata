import unittest

from app.rds.uecp import (
    UECPFrameError,
    crc16_uecp,
    decode_frame,
    encode_frame,
)


class UECPFrameTests(unittest.TestCase):
    def test_crc_reference_string(self):
        self.assertEqual(crc16_uecp(b"123456789"), 0xD64E)

    def test_encode_decode_round_trip(self):
        message = bytes((0x01, 0x02, 0xFD, 0xFE, 0xFF, 0x00))
        frame = encode_frame(
            message, site_address=0x155, encoder_address=0x2A, sequence=0x37
        )
        decoded = decode_frame(frame)
        self.assertEqual(decoded.message, message)
        self.assertEqual(decoded.site_address, 0x155)
        self.assertEqual(decoded.encoder_address, 0x2A)
        self.assertEqual(decoded.sequence, 0x37)
        self.assertEqual(frame[0], 0xFE)
        self.assertEqual(frame[-1], 0xFF)

    def test_empty_message_field(self):
        decoded = decode_frame(encode_frame(b""))
        self.assertEqual(decoded.message, b"")

    def test_rejects_bad_delimiters(self):
        with self.assertRaises(UECPFrameError):
            decode_frame(b"\x00\x00\x00\x00\x00\x00\x00")

    def test_rejects_corrupt_crc(self):
        frame = bytearray(encode_frame(b"test"))
        frame[-2] ^= 0x01
        with self.assertRaises(UECPFrameError):
            decode_frame(bytes(frame))

    def test_rejects_message_length_overflow(self):
        with self.assertRaises(ValueError):
            encode_frame(b"x" * 256)

    def test_rejects_invalid_addresses_and_sequence(self):
        with self.assertRaises(ValueError):
            encode_frame(b"x", site_address=1024)
        with self.assertRaises(ValueError):
            encode_frame(b"x", encoder_address=64)
        with self.assertRaises(ValueError):
            encode_frame(b"x", sequence=256)

    def test_rejects_invalid_escape_sequence(self):
        # FE, FD 03, FF: FD 03 is not a valid UECP escape.
        with self.assertRaises(UECPFrameError):
            decode_frame(bytes((0xFE, 0xFD, 0x03, 0xFF)))


    def test_rejects_truncated_escape_sequence(self):
        with self.assertRaisesRegex(UECPFrameError, "Incomplete UECP escape"):
            decode_frame(bytes((0xFE, 0x00, 0x00, 0x00, 0x01, 0xFD, 0xFF)))

    def test_rejects_unescaped_delimiter_inside_frame(self):
        with self.assertRaisesRegex(UECPFrameError, "Unescaped UECP frame delimiter"):
            decode_frame(bytes((0xFE, 0x00, 0x00, 0x00, 0x01, 0xFE, 0x00, 0x00, 0xFF)))

    def test_rejects_declared_message_length_mismatch(self):
        frame = bytearray(encode_frame(b"abc"))
        # Change the declared message length while retaining the original body and CRC.
        body_index = 1
        frame[body_index + 3] = 2
        with self.assertRaisesRegex(UECPFrameError, "message length mismatch"):
            decode_frame(bytes(frame))


if __name__ == "__main__":
    unittest.main()
