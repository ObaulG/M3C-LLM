import os
import unittest


STATIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "static"))
CHAT_SCRIPTS = ("m3c-chatbot.js", "chatFunctions.js", "feedback.js")


class TestChatApiUrls(unittest.TestCase):
    def test_chat_scripts_do_not_use_localhost(self):
        for filename in CHAT_SCRIPTS:
            with self.subTest(filename=filename):
                with open(os.path.join(STATIC_DIR, filename), encoding="utf-8") as script:
                    content = script.read()
                self.assertNotIn("localhost:8000", content)
                self.assertNotIn("127.0.0.1:8000", content)

    def test_chat_endpoints_are_relative(self):
        expected = {
            "m3c-chatbot.js": (
                "const API_URL_RAG = '/api/query/rag';",
                "const API_URL_SIMPLE = '/api/query/simple';",
                "const API_URL_COMPARE = '/api/query/compare';",
                "const API_URL_RAG_HISTORY = '/api/query/single-doc-rag';",
            ),
            "chatFunctions.js": (
                "const API_URL_OBSERVATION_OPEN = '/api/observations/document-open';",
                "const API_URL_OBSERVATION_CLOSE = '/api/observations/document-close';",
                "let pdfUrl = `/get_pdf/by_id?resource_id=${resource_id}`;",
            ),
            "feedback.js": (
                "const API_URL_FEEDBACK = '/api/feedback';",
            ),
        }
        for filename, snippets in expected.items():
            with self.subTest(filename=filename):
                with open(os.path.join(STATIC_DIR, filename), encoding="utf-8") as script:
                    content = script.read()
                for snippet in snippets:
                    self.assertIn(snippet, content)


if __name__ == "__main__":
    unittest.main()
