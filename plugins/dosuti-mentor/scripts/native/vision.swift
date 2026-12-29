import Foundation
import Vision
import ImageIO

struct Input: Decodable { let id: String; let path: String; let roi: [Double]? }
struct Box: Encodable { let x: Double; let y: Double; let width: Double; let height: Double }
struct Line: Encodable { let text: String; let confidence: Float; let box: Box }
struct Output: Encodable { let id: String; let seconds: Double; let lines: [Line]; let error: String? }

let inputs = try JSONDecoder().decode([Input].self, from: Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1])))
var results: [Output] = []
for input in inputs {
    let start = Date()
    do {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.usesLanguageCorrection = false
        request.recognitionLanguages = ["en-US"]
        guard let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: input.path) as CFURL, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil),
              image.width * image.height <= 12_000_000 else {
            throw NSError(domain: "OCR", code: 2, userInfo: [NSLocalizedDescriptionKey: "Invalid image"])
        }
        let width = Double(image.width), height = Double(image.height)
        var crop = CGRect(x: 0, y: 0, width: width, height: height)
        if let roi = input.roi {
            guard roi.count == 4, roi.allSatisfy({ $0.isFinite }), roi[0] >= 0, roi[1] >= 0,
                  roi[2] > 0, roi[3] > 0, roi[0]+roi[2] <= 1, roi[1]+roi[3] <= 1 else {
                throw NSError(domain: "OCR", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid ROI"])
            }
            crop = CGRect(x: roi[0]*width, y: roi[1]*height,
                          width: roi[2]*width, height: roi[3]*height).integral.intersection(crop)
        }
        guard let cropped = input.roi == nil ? image : image.cropping(to: crop) else {
            throw NSError(domain: "OCR", code: 3, userInfo: [NSLocalizedDescriptionKey: "Invalid crop"])
        }
        let handler = VNImageRequestHandler(cgImage: cropped, options: [:])
        try handler.perform([request])
        let lines = (request.results ?? []).compactMap { observation -> Line? in
            guard let candidate = observation.topCandidates(1).first else { return nil }
            let r = observation.boundingBox
            // Vision returns bottom-left coordinates in the actual cropped pixels.
            let box = Box(x: (crop.minX + r.minX * crop.width) / width,
                          y: (crop.minY + (1-r.maxY) * crop.height) / height,
                          width: r.width * crop.width / width, height: r.height * crop.height / height)
            return Line(text: candidate.string, confidence: candidate.confidence,
                        box: box)
        }
        results.append(Output(id: input.id, seconds: Date().timeIntervalSince(start), lines: lines, error: nil))
    } catch {
        results.append(Output(id: input.id, seconds: Date().timeIntervalSince(start), lines: [], error: String(describing: error)))
    }
}
let encoder = JSONEncoder(); encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
FileHandle.standardOutput.write(try encoder.encode(results))
