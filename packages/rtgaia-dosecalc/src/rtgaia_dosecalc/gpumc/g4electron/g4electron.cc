// 電子輸運的參考程式（Geant4，標準電磁 opt4 或 opt0）：驗證 GPU Monte Carlo 的電子用。
//
// 一塊 NIST 材質的平板（側向夠寬），沿深度切成薄層（真的幾何層 —— 步伐停在層界上，沒有分格誤差）；電子筆形束
// 從上游面沿 +z 射入。每個歷史的平均：
//   depth.f64   每一層沉積的能量（MeV）
//   exit_e.f64  穿出下游面的一次電子：動能直方圖
//   exit_t.f64  同上、動能高於入射一半的：與 +z 的夾角直方圖（排除 δ 射線）
//   summary.json  歷史數、穿出的一次電子數、平均出射動能與 cos（> 入射一半的）
// 可以關掉：多重散射（e-、e+ 的 msc process）、能量損失漲落。
// `lambda`：不跑模擬，印出這個材質的多重散射截面（表上的、即時算的、GS 模型的）與 GS 的散射強度修正、Mott 修正因子。
//
// 輸入（stdin，一行一個）：
//   material G4_WATER
//   slab <厚度 mm> <層數> <側向半寬 mm>
//   beam <動能 MeV>
//   physics opt4|opt0 [nomsc] [nofluct]
//   cut <mm>
//   exit <動能格數> <最大動能 MeV> <夾角格數> <最大夾角 rad>
//   run <歷史數> <執行緒數> <亂數種子>
//   lambda
//   output <目錄>

#include <G4Box.hh>
#include <G4Electron.hh>
#include <G4EmCalculator.hh>
#include <G4EmParameters.hh>
#include <G4EmStandardPhysics.hh>
#include <G4EmStandardPhysics_option4.hh>
#include <G4GoudsmitSaundersonMscModel.hh>
#include <G4GoudsmitSaundersonTable.hh>
#include <G4LogicalVolume.hh>
#include <G4LogicalVolumeStore.hh>
#include <G4NistManager.hh>
#include <G4PVPlacement.hh>
#include <G4PVReplica.hh>
#include <G4ParticleGun.hh>
#include <G4ProcessManager.hh>
#include <G4ProductionCutsTable.hh>
#include <G4RunManagerFactory.hh>
#include <G4Step.hh>
#include <G4SystemOfUnits.hh>
#include <G4Track.hh>
#include <G4UImanager.hh>
#include <G4UserEventAction.hh>
#include <G4UserSteppingAction.hh>
#include <G4VModularPhysicsList.hh>
#include <G4VMultipleScattering.hh>
#include <G4VUserActionInitialization.hh>
#include <G4VUserDetectorConstruction.hh>
#include <G4VUserPrimaryGeneratorAction.hh>
#include <Randomize.hh>

#include <cmath>
#include <fstream>
#include <iostream>
#include <mutex>
#include <sstream>
#include <string>
#include <vector>

struct Config {
  std::string material = "G4_WATER", physics = "opt4", output = ".";
  double thick = 10, half = 500, e0 = 10, cut = 0.5;
  int layers = 10, threads = 1;
  long histories = 1000, seed = 1;
  bool msc = true, fluct = true, exitOn = false, lambda = false;
  int nE = 1, nT = 1;
  double eMax = 1, tMax = 1;
};
Config gCfg;
std::mutex gMutex;
std::vector<double> gDepth, gExitE, gExitT;
double gTransmitted = 0, gSumE = 0, gSumCos = 0;

class Detector : public G4VUserDetectorConstruction {
 public:
  G4VPhysicalVolume* Construct() override {
    auto* nist = G4NistManager::Instance();
    auto* vac = nist->FindOrBuildMaterial("G4_Galactic");
    auto* mat = nist->FindOrBuildMaterial(gCfg.material);
    if (!mat) G4Exception("g4electron", "mat", FatalException, ("沒有 NIST 材質 " + gCfg.material).c_str());
    const double h = gCfg.half * mm, t = gCfg.thick * mm;
    auto* world = new G4LogicalVolume(new G4Box("World", h * 1.2, h * 1.2, t + 100 * mm), vac, "World");
    auto* pw = new G4PVPlacement(nullptr, {}, world, "World", nullptr, false, 0);
    auto* slab = new G4LogicalVolume(new G4Box("Slab", h, h, t / 2), mat, "Slab");
    new G4PVPlacement(nullptr, {0, 0, t / 2}, slab, "Slab", world, false, 0);
    auto* layer = new G4LogicalVolume(new G4Box("Layer", h, h, t / 2 / gCfg.layers), mat, "Layer");
    new G4PVReplica("Layer", layer, slab, kZAxis, gCfg.layers, t / gCfg.layers);
    return pw;
  }
};

class Physics : public G4VModularPhysicsList {
 public:
  Physics() {
    if (gCfg.physics == "opt0")
      RegisterPhysics(new G4EmStandardPhysics());
    else
      RegisterPhysics(new G4EmStandardPhysics_option4());
    if (!gCfg.fluct) G4EmParameters::Instance()->SetLossFluctuations(false);
  }
  void SetCuts() override { SetDefaultCutValue(gCfg.cut * mm); }
};

class Gun : public G4VUserPrimaryGeneratorAction {
 public:
  Gun() : fGun(new G4ParticleGun(1)) {
    fGun->SetParticleDefinition(G4Electron::Definition());
    fGun->SetParticleMomentumDirection({0, 0, 1});
    fGun->SetParticlePosition({0, 0, -1e-3 * mm});
  }
  ~Gun() override { delete fGun; }
  void GeneratePrimaries(G4Event* ev) override {
    fGun->SetParticleEnergy(gCfg.e0 * MeV);
    fGun->GeneratePrimaryVertex(ev);
  }

 private:
  G4ParticleGun* fGun;
};

struct EventBuffer {
  std::vector<double> depth, exitE, exitT;
  double transmitted = 0, sumE = 0, sumCos = 0;
};
G4ThreadLocal EventBuffer* tBuf = nullptr;

class Stepping : public G4UserSteppingAction {
 public:
  void UserSteppingAction(const G4Step* step) override {
    auto* pre = step->GetPreStepPoint();
    auto* post = step->GetPostStepPoint();
    const auto* pv = pre->GetPhysicalVolume();
    if (pv && pv->GetName() == "Layer") tBuf->depth[pre->GetTouchable()->GetReplicaNumber(0)] += step->GetTotalEnergyDeposit() / MeV;
    if (!gCfg.exitOn) return;
    const auto* track = step->GetTrack();
    if (track->GetTrackID() != 1 || post->GetStepStatus() != fGeomBoundary) return;
    const auto* next = post->GetPhysicalVolume();
    if (!pv || pv->GetName() != "Layer" || (next && next->GetName() != "World")) return;
    const auto& d = post->GetMomentumDirection();
    if (post->GetPosition().z() < gCfg.thick * mm - 1e-6 * mm || d.z() <= 0) return;
    const double e = post->GetKineticEnergy() / MeV, th = std::acos(std::min(1.0, d.z()));
    const int ie = static_cast<int>(e / gCfg.eMax * gCfg.nE), it = static_cast<int>(th / gCfg.tMax * gCfg.nT);
    if (ie >= 0 && ie < gCfg.nE) tBuf->exitE[ie] += 1;
    if (e < 0.5 * gCfg.e0) return;  // 夾角、平均能量與 cos 只算動能高於入射一半的（一次電子；δ 射線最多一半）
    if (it >= 0 && it < gCfg.nT) tBuf->exitT[it] += 1;
    tBuf->transmitted += 1;
    tBuf->sumE += e;
    tBuf->sumCos += d.z();
  }
};

class Events : public G4UserEventAction {
 public:
  void BeginOfEventAction(const G4Event*) override {
    if (!tBuf) tBuf = new EventBuffer;
    tBuf->depth.assign(gCfg.layers, 0.0);
    tBuf->exitE.assign(gCfg.nE, 0.0);
    tBuf->exitT.assign(gCfg.nT, 0.0);
    tBuf->transmitted = tBuf->sumE = tBuf->sumCos = 0;
  }
  void EndOfEventAction(const G4Event*) override {
    std::lock_guard<std::mutex> lock(gMutex);
    for (int i = 0; i < gCfg.layers; i++) gDepth[i] += tBuf->depth[i];
    for (int i = 0; i < gCfg.nE; i++) gExitE[i] += tBuf->exitE[i];
    for (int i = 0; i < gCfg.nT; i++) gExitT[i] += tBuf->exitT[i];
    gTransmitted += tBuf->transmitted;
    gSumE += tBuf->sumE;
    gSumCos += tBuf->sumCos;
  }
};

class Actions : public G4VUserActionInitialization {
 public:
  void Build() const override {
    SetUserAction(new Gun);
    SetUserAction(new Stepping);
    SetUserAction(new Events);
  }
};

static void WriteF64(const std::string& path, const std::vector<double>& v, double scale) {
  std::ofstream f(path, std::ios::binary);
  for (double x : v) {
    const double y = x * scale;
    f.write(reinterpret_cast<const char*>(&y), sizeof y);
  }
}

// 這個材質的多重散射截面與修正因子（GS 模型的 GetTransportMeanFreePath 用模型內部的 couple，外面設不到 ——
// 改成 CrossSectionPerVolume ＋ 自己建的 GS 表算散射強度修正）
static void WriteLambda() {
  G4EmCalculator calc;
  const auto* mat = G4NistManager::Instance()->FindOrBuildMaterial(gCfg.material);
  const auto* lv = G4LogicalVolumeStore::GetInstance()->GetVolume("Layer");
  const G4MaterialCutsCouple* couple = lv ? lv->GetMaterialCutsCouple() : nullptr;
  auto* pm = G4Electron::Definition()->GetProcessManager();
  G4GoudsmitSaundersonMscModel* gs = nullptr;
  for (size_t i = 0; i < pm->GetProcessList()->size(); ++i) {
    auto* proc = (*pm->GetProcessList())[i];
    if (proc->GetProcessName() == "msc")
      gs = dynamic_cast<G4GoudsmitSaundersonMscModel*>(static_cast<G4VMultipleScattering*>(proc)->EmModel(0));
  }
  G4GoudsmitSaundersonTable mott(true);
  mott.SetOptionMottCorrection(true);
  mott.Initialise(1 * keV, 100 * MeV);
  std::ofstream o(gCfg.output + "/lambda.txt");
  for (double e : {0.1, 0.3, 1.0, 3.0, 6.0, 12.0, 20.0}) {
    const double get = calc.GetCrossSectionPerVolume(e * MeV, G4Electron::Definition(), "msc", mat) * mm;
    const double comp = calc.ComputeCrossSectionPerVolume(e * MeV, G4Electron::Definition(), "msc", mat) * mm;
    double scp = -1, cspv = -1;
    if (gs && couple) {
      scp = mott.ComputeScatteringPowerCorrection(couple, e * MeV);
      cspv = gs->CrossSectionPerVolume(mat, G4Electron::Definition(), e * MeV, 0, 0) * mm;
    }
    const double pt2 = e * (e + 2.0 * CLHEP::electron_mass_c2);
    const double b2 = pt2 / (pt2 + CLHEP::electron_mass_c2 * CLHEP::electron_mass_c2);
    double scr = 1, q1 = 1, g2 = 1;
    mott.GetMottCorrectionFactors(std::log(e), b2, static_cast<int>(mat->GetIndex()), scr, q1, g2);
    o << e << " get " << get << " compute " << comp << " model_cspv " << cspv << " gs_scp " << scp << " mott_scrA "
      << scr << " mott_q1 " << q1 << " mott_g2g1 " << g2 << "\n";
  }
}

int main() {
  std::string line;
  while (std::getline(std::cin, line)) {
    std::istringstream s(line);
    std::string k;
    if (!(s >> k)) continue;
    if (k == "material") {
      s >> gCfg.material;
    } else if (k == "slab") {
      s >> gCfg.thick >> gCfg.layers >> gCfg.half;
    } else if (k == "beam") {
      s >> gCfg.e0;
    } else if (k == "physics") {
      s >> gCfg.physics;
      std::string opt;
      while (s >> opt) {
        if (opt == "nomsc") gCfg.msc = false;
        if (opt == "nofluct") gCfg.fluct = false;
      }
    } else if (k == "cut") {
      s >> gCfg.cut;
    } else if (k == "exit") {
      s >> gCfg.nE >> gCfg.eMax >> gCfg.nT >> gCfg.tMax;
      gCfg.exitOn = true;
    } else if (k == "run") {
      s >> gCfg.histories >> gCfg.threads >> gCfg.seed;
    } else if (k == "lambda") {
      gCfg.lambda = true;
    } else if (k == "output") {
      s >> gCfg.output;
    }
  }
  gDepth.assign(gCfg.layers, 0.0);
  gExitE.assign(gCfg.nE, 0.0);
  gExitT.assign(gCfg.nT, 0.0);
  G4Random::setTheSeed(gCfg.seed);
  auto* rm = G4RunManagerFactory::CreateRunManager(gCfg.lambda ? G4RunManagerType::Serial : G4RunManagerType::Default);
  if (!gCfg.lambda) rm->SetNumberOfThreads(gCfg.threads);
  rm->SetUserInitialization(new Detector);
  rm->SetUserInitialization(new Physics);
  rm->SetUserInitialization(new Actions);
  rm->Initialize();
  if (gCfg.lambda) {
    rm->BeamOn(0);
    WriteLambda();
    delete rm;
    return 0;
  }
  if (!gCfg.msc) {
    // UI 指令在 BeamOn 時會廣播到每個工作執行緒（主執行緒的 process table 不會）
    G4UImanager::GetUIpointer()->ApplyCommand("/process/inactivate msc e-");
    G4UImanager::GetUIpointer()->ApplyCommand("/process/inactivate msc e+");
  }
  rm->BeamOn(static_cast<G4int>(gCfg.histories));
  const double n = static_cast<double>(gCfg.histories);
  WriteF64(gCfg.output + "/depth.f64", gDepth, 1.0 / n);
  WriteF64(gCfg.output + "/exit_e.f64", gExitE, 1.0 / n);
  WriteF64(gCfg.output + "/exit_t.f64", gExitT, 1.0 / n);
  std::ofstream j(gCfg.output + "/summary.json");
  j << "{\"histories\": " << gCfg.histories << ", \"transmitted\": " << gTransmitted / n
    << ", \"mean_exit_energy_mev\": " << (gTransmitted > 0 ? gSumE / gTransmitted : 0.0)
    << ", \"mean_exit_cos\": " << (gTransmitted > 0 ? gSumCos / gTransmitted : 0.0) << ", \"physics\": \""
    << gCfg.physics << (gCfg.msc ? "" : "+nomsc") << (gCfg.fluct ? "" : "+nofluct") << "\"}\n";
  delete rm;
  return 0;
}
