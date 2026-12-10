"""The name of the package in JDownloader may differ from the title (#1177).

JDownloader builds the name of a package from the file names of its links and
takes over the name of the release only sometimes. The title of a release
carries a suffix in parentheses - `(DDL)` for example - that JDownloader
drops when it groups the links.

The monitoring looked for the title **inside** the name of the package. A
package whose name was shortened therefore never matched: the download ran,
but the bridge did not see it and ended the job in a timeout after 30
minutes.

What is checked is behaviour: the match finds the package in both directions.
"""

from app.download_handler import package_matches

TITEL = "The.Autopsy.of.Jane.Doe.2016.German.DTS.DL.1080p.BluRay.x264-Pate.(DDL)"

NAME_VON_JDOWNLOADER = "The.Autopsy.of.Jane.Doe.2016.German.DTS.DL.1080p.BluRay.x264-Pate"


def test_der_name_von_jdownloader_ohne_suffix_wird_gefunden():
    """JDownloader drops the suffix in parentheses - the package matches."""
    assert package_matches(TITEL, NAME_VON_JDOWNLOADER) is True


def test_der_vollstaendige_name_wird_gefunden():
    """The full name of the release matches of course."""
    assert package_matches(TITEL, TITEL) is True


def test_ein_gekuerzter_name_wird_gefunden():
    """JDownloader truncates long names - the package still matches."""
    assert package_matches(TITEL, NAME_VON_JDOWNLOADER[:40]) is True


def test_ein_fremdes_paket_wird_nicht_gefunden():
    """A package of another release does not match."""
    assert package_matches(TITEL, "The.Batman.2022.German.DL.EAC3.1080p") is False


def test_ein_zu_kurzer_name_wird_nicht_gefunden():
    """A name of a few letters says nothing - it must not match."""
    assert package_matches(TITEL, "DVD") is False
    assert package_matches("", "") is False
