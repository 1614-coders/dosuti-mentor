// Build against the pinned, ASR-only FluidAudio v0.18.6 checkout; no runtime downloads.
import CoreML
import FluidAudio
import Foundation

struct Request: Decodable { let id: Int; let path: String }
struct Reply: Encodable { let id: Int; let result: ASRResult }
let config = MLModelConfiguration()
config.computeUnits = .cpuAndNeuralEngine
let directory = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let models = try AsrModels.loadLocal(from: directory, version: .v3, configuration: config,
    encoderPrecision: .int8V2, encoderComputeUnits: .cpuAndNeuralEngine)
let manager = AsrManager()
try await manager.loadModels(models)
let encoder = JSONEncoder()
while let line = readLine() {
    let request = try JSONDecoder().decode(Request.self, from: Data(line.utf8))
    var state = TdtDecoderState.make()
    let result = try await manager.transcribe(URL(fileURLWithPath: request.path),
        decoderState: &state, language: nil)
    FileHandle.standardOutput.write(try encoder.encode(Reply(id: request.id, result: result)) + Data([10]))
}
