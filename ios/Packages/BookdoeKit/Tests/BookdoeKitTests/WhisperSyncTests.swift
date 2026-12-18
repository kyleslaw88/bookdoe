import XCTest
@testable import BookdoeKit

final class WhisperSyncTests: XCTestCase {
    func testPdfPageFromPercent() {
        XCTAssertEqual(SyncedPlace.pdfPage(percent: 0.5, pageCount: 200), 100)
        XCTAssertEqual(SyncedPlace.pdfPage(percent: 0, pageCount: 200), 1)
        XCTAssertEqual(SyncedPlace.pdfPage(percent: 1, pageCount: 200), 200)
        XCTAssertNil(SyncedPlace.pdfPage(percent: 0.5, pageCount: 0))
    }
}
