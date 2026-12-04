"""Additional coverage tests for contract_analysis_tools."""

from unittest.mock import AsyncMock, patch

from src.services.agents.internal_tools import contract_analysis_tools as cat

READ_FILE = "src.services.agents.internal_tools.file_tools.internal_read_file"
MOD = "src.services.agents.internal_tools.contract_analysis_tools"


def _issue(name):
    return {"issue": name, "description": f"{name} description", "recommendation": f"Fix {name}"}


class TestAnalyzeContract:
    async def test_read_error_is_returned(self, tmp_path):
        f = tmp_path / "c.txt"
        f.write_text("x")
        with patch(READ_FILE, AsyncMock(return_value={"error": "Access denied"})) as read:
            result = await cat.internal_analyze_contract(str(f))
        assert result == {"error": "Access denied"}
        read.assert_awaited_once_with(str(f))

    async def test_media_file_not_supported_yet(self, tmp_path):
        f = tmp_path / "c.pdf"
        f.write_bytes(b"%PDF")
        with patch(READ_FILE, AsyncMock(return_value={"file_type": "media"})):
            result = await cat.internal_analyze_contract(str(f))
        assert "Cannot analyze .pdf files yet" in result["error"]
        assert "suggestion" in result

    async def test_short_text_rejected(self, tmp_path):
        f = tmp_path / "c.txt"
        f.write_text("x")
        with patch(READ_FILE, AsyncMock(return_value={"file_type": "text", "content": "too short"})):
            result = await cat.internal_analyze_contract(str(f))
        assert result == {
            "success": False,
            "error": "Contract text is too short or empty. Please provide a valid contract.",
        }

    async def test_unknown_file_type_treated_as_empty(self, tmp_path):
        f = tmp_path / "c.txt"
        f.write_text("x")
        with patch(READ_FILE, AsyncMock(return_value={"file_type": "other"})):
            result = await cat.internal_analyze_contract(str(f))
        assert result["success"] is False
        assert "too short or empty" in result["error"]

    async def test_reader_exception(self, tmp_path):
        f = tmp_path / "c.txt"
        f.write_text("x")
        with patch(READ_FILE, AsyncMock(side_effect=RuntimeError("disk error"))):
            result = await cat.internal_analyze_contract(str(f))
        assert result == {"success": False, "error": "Failed to analyze contract: disk error"}


class TestGenerateReport:
    async def test_generator_exception(self):
        with patch(f"{MOD}._generate_markdown_report", side_effect=KeyError("issue")):
            result = await cat.internal_generate_contract_report({"file_name": "c.txt"}, report_format="markdown")
        assert result["success"] is False
        assert result["error"].startswith("Failed to generate report:")


class TestCommonIssues:
    def test_one_sided_liability_flagged(self):
        text = "The provider is not liable for damages. The provider is not liable for delays. Client shall be liable."
        elements = cat._extract_contract_elements(text)
        issues = cat._analyze_common_issues(text, elements)
        assert "One-Sided Liability Limitations" in [i["issue"] for i in issues["critical"]]

    def test_balanced_liability_not_flagged(self):
        text = "Provider is not liable for delays. Provider shall be liable for breach. Client shall be liable too."
        elements = cat._extract_contract_elements(text)
        issues = cat._analyze_common_issues(text, elements)
        assert "One-Sided Liability Limitations" not in [i["issue"] for i in issues["critical"]]


class TestRecommendations:
    def test_includes_critical_and_top_two_moderate(self):
        findings = {
            "critical": [_issue("c1")],
            "moderate": [_issue("m1"), _issue("m2"), _issue("m3")],
        }
        recs = cat._generate_recommendations(findings, risk_score=10)
        assert recs[0] == "URGENT: Fix c1"
        assert recs[-2:] == ["Fix m1", "Fix m2"]
        assert "Fix m3" not in recs


class TestMarkdownReport:
    def test_full_report_sections(self):
        data = {
            "file_name": "nda.txt",
            "contract_type": "NDA",
            "analysis_type": "risk_assessment",
            "risk_score": 55,
            "executive_summary": "Summary here",
            "findings": {
                "critical": [_issue("Crit")],
                "moderate": [_issue("Mod")],
                "minor": [_issue("Min")],
            },
            "recommendations": ["Do A", "Do B"],
            "metadata": {
                "word_count": 321,
                "contract_elements": {"has_termination_clause": True, "has_governing_law": False},
            },
            "note": "Custom note.",
        }
        report = cat._generate_markdown_report(data, include_raw_findings=True)
        assert "- **File Name:** nda.txt" in report
        assert "- **Analysis Type:** Risk Assessment" in report
        assert "- **Risk Score:** 55/100" in report
        assert "- **Word Count:** 321" in report
        assert "#### 1. Crit\n\n**Concern:** Crit description\n\n**Recommendation:** Fix Crit" in report
        assert "#### 1. Mod\n\n**Concern:** Mod description" in report
        assert "#### 1. Min\n\n**Note:** Min description\n\n**Suggestion:** Fix Min" in report
        assert "1. Do A\n2. Do B\n" in report
        assert "| Termination Clause | ✅ Yes |" in report
        assert "| Governing Law | ❌ No |" in report
        assert "**Custom note.**" in report

    def test_empty_report_defaults(self):
        report = cat._generate_markdown_report({}, include_raw_findings=False)
        assert "No summary available" in report
        assert "No specific recommendations at this time." in report
        assert "Critical Issues" not in report
        assert "Contract Elements Checklist" not in report
