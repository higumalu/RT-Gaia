// 產生 GPU Monte Carlo 引擎用的物理資料表：每個材質、每個能量的截面與阻擋本領。
//
// 在 OpenTOPAS 的官方映像裡編譯、執行（同一版 Geant4 11.4.2、同一套 G4EMLOW 資料、同一個物理列表
// G4EmStandardPhysics_option4 —— 跟參考引擎一樣）。用 G4EmCalculator 算，結果寫成純文字表。
//
// 輸入（stdin）：
//   cuts <電子 δ 射線門檻 MeV> <制動輻射光子門檻 MeV>
//   grid <最低 MeV> <最高 MeV> <點數>
//   material <名稱> <密度 g/cm3> <元素數> <符號 質量分率> ... [nist <G4 NIST 材質> | I <平均激發能 eV>]
//     有 nist：直接用 Geant4 的 NIST 材質（平均激發能、密度效應參數照它的；例如水的 I ＝ 78 eV，ICRU 90），
//     元素組成只給 Python 端的彈性散射用。I：照元素組成建、平均激發能用給的值（組織用 ICRU 37 凝態規則算的）。
//     都沒有：照元素組成建（I 由元素的值照 Bragg 法則推，水會只有約 69 eV）
// 輸出（stdout）：每個材質一段
//   material <名稱> <密度>
//   <E MeV> <光電 1/mm> <康普頓 1/mm> <成對 1/mm> <雷利 1/mm>
//           <e- 受限阻擋本領 MeV/mm> <e- 全阻擋本領 MeV/mm> <e- 硬 Møller 1/mm> <e- 硬制動 1/mm> <e- 1/λ1 1/mm>
//           <e+ 受限阻擋本領> <e+ 硬 Bhabha 1/mm> <e+ 硬制動 1/mm> <e+ 1/λ1> <e+ 互毀 1/mm>
//           <e- 全游離阻擋本領 MeV/mm> <e- 全制動阻擋本領 MeV/mm>
//           <e- 制動截面 × 12：光子能量 > k_j 的 1/mm> <e+ 同上 × 12>
//           <e- Mott 修正：Q1 因子> <e- G2/G1 因子> <e+ Q1> <e+ G2/G1>
//   k_j ＝ k_cut·(E／k_cut)^(j／11)，j ＝ 0…11（j ＝ 0 就是硬制動截面）—— kernel 從這個累積分佈抽光子能量
//   （Seltzer–Berger 的形狀，跟 Geant4 一樣；不用 1/k 或 Bethe–Heitler 近似）
//   end
#include <cmath>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

#include "G4Box.hh"
#include "G4EmCalculator.hh"
#include "G4EmParameters.hh"
#include "G4Electron.hh"
#include "G4EmStandardPhysics_option4.hh"
#include "G4Gamma.hh"
#include "G4GoudsmitSaundersonTable.hh"
#include "G4IonisParamMat.hh"
#include "G4LogicalVolume.hh"
#include "G4Material.hh"
#include "G4NistManager.hh"
#include "G4PVPlacement.hh"
#include "G4ParticleGun.hh"
#include "G4Positron.hh"
#include "G4ProductionCutsTable.hh"
#include "G4RunManager.hh"
#include "G4SystemOfUnits.hh"
#include "G4VModularPhysicsList.hh"
#include "G4VUserDetectorConstruction.hh"
#include "G4VUserPrimaryGeneratorAction.hh"

namespace {

struct MaterialSpec {
  std::string name;
  double density;
  std::vector<std::pair<std::string, double>> fractions;
  std::string nist;
  double mean_ev = 0;
};

std::vector<G4Material*> gMaterials;

class Detector : public G4VUserDetectorConstruction {
 public:
  explicit Detector(const std::vector<MaterialSpec>& specs) : fSpecs(specs) {}
  G4VPhysicalVolume* Construct() override {
    auto nist = G4NistManager::Instance();
    auto world = new G4LogicalVolume(new G4Box("W", 10 * m, 10 * m, 10 * m), nist->FindOrBuildMaterial("G4_Galactic"), "W");
    auto worldPV = new G4PVPlacement(nullptr, {}, world, "W", nullptr, false, 0);
    int i = 0;
    for (const auto& s : fSpecs) {
      G4Material* mat = nullptr;
      if (!s.nist.empty()) {
        // NIST 材質用自己的名字建一份（同樣的元素、I 與密度效應），名稱跟表一致
        const G4Material* base = nist->FindOrBuildMaterial(s.nist);
        if (base == nullptr) G4Exception("g4tables", "mat", FatalException, ("沒有 NIST 材質 " + s.nist).c_str());
        mat = new G4Material(s.name, s.density * g / cm3, base);
        // 以基底材質建的不會帶上它的 I（G4IonisParamMat 照元素重算）：照抄
        mat->GetIonisation()->SetMeanExcitationEnergy(base->GetIonisation()->GetMeanExcitationEnergy());
      } else {
        mat = new G4Material(s.name, s.density * g / cm3, static_cast<int>(s.fractions.size()));
        for (const auto& [sym, w] : s.fractions) mat->AddElement(nist->FindOrBuildElement(sym), w);
        if (s.mean_ev > 0) mat->GetIonisation()->SetMeanExcitationEnergy(s.mean_ev * eV);
      }
      gMaterials.push_back(mat);
      // 每個材質一個小盒子：G4EmCalculator 的 Get* 要材質真的在幾何裡（才有 couple）
      auto lv = new G4LogicalVolume(new G4Box(s.name, 1 * cm, 1 * cm, 1 * cm), mat, s.name);
      new G4PVPlacement(nullptr, {-9 * m + i * 3 * cm, 0, 0}, lv, s.name, world, false, i);
      ++i;
    }
    return worldPV;
  }

 private:
  std::vector<MaterialSpec> fSpecs;
};

class Physics : public G4VModularPhysicsList {
 public:
  Physics() { RegisterPhysics(new G4EmStandardPhysics_option4()); }
};

class Gun : public G4VUserPrimaryGeneratorAction {
 public:
  Gun() : fGun(new G4ParticleGun(1)) { fGun->SetParticleDefinition(G4Gamma::Definition()); }
  ~Gun() override { delete fGun; }
  void GeneratePrimaries(G4Event* e) override { fGun->GeneratePrimaryVertex(e); }

 private:
  G4ParticleGun* fGun;
};

}  // namespace

int main() {
  double tcut = 0.1, kcut = 0.05, e_lo = 0.001, e_hi = 25.0;
  int n = 300;
  std::vector<MaterialSpec> specs;
  std::string line;
  while (std::getline(std::cin, line)) {
    std::istringstream in(line);
    std::string key;
    if (!(in >> key)) continue;
    if (key == "cuts") {
      in >> tcut >> kcut;
    } else if (key == "grid") {
      in >> e_lo >> e_hi >> n;
    } else if (key == "material") {
      MaterialSpec s;
      int k = 0;
      in >> s.name >> s.density >> k;
      for (int j = 0; j < k; ++j) {
        std::string sym;
        double w = 0;
        in >> sym >> w;
        if (w > 0) s.fractions.emplace_back(sym, w);
      }
      std::string tag;
      if (in >> tag) {
        if (tag == "nist") in >> s.nist;
        if (tag == "I") in >> s.mean_ev;
      }
      specs.push_back(s);
    }
  }

  auto run = new G4RunManager();
  run->SetUserInitialization(new Detector(specs));
  run->SetUserInitialization(new Physics());
  run->SetUserAction(new Gun());
  // 表的上下限要包住我們的能量格子；cut 給得很小，讓 Get* 用的 couple 不影響我們自己算的受限量
  G4EmParameters::Instance()->SetLowestElectronEnergy(1 * keV);
  G4EmParameters::Instance()->SetMaxEnergy(100 * MeV);
  run->Initialize();
  run->BeamOn(0);  // 建物理表

  G4EmCalculator calc;
  // 多重散射的 Mott 修正因子（Geant4 GS 的表，資料是 ELSEPA 的部分波結果）：msc 的「截面」
  // （CrossSectionPerVolume，Geant4 註明只給測試用）只含屏蔽參數的修正；Q1、G2/G1 因子另外匯出（Python 端目前不套用）
  G4GoudsmitSaundersonTable mott_e(true), mott_p(false);
  mott_e.SetOptionMottCorrection(true);
  mott_p.SetOptionMottCorrection(true);
  mott_e.Initialise(1 * keV, 100 * MeV);
  mott_p.Initialise(1 * keV, 100 * MeV);
  const auto* em = G4Electron::Definition();
  const auto* ep = G4Positron::Definition();
  const auto* gm = G4Gamma::Definition();
  std::cout.precision(8);
  for (auto* mat : gMaterials) {
    std::cerr << "material " << mat->GetName() << " I " << mat->GetIonisation()->GetMeanExcitationEnergy() / eV << " eV\n";
    std::cout << "material " << mat->GetName() << " " << mat->GetDensity() / (g / cm3) << "\n";
    for (int i = 0; i < n; ++i) {
      const double e = e_lo * std::pow(e_hi / e_lo, static_cast<double>(i) / (n - 1)) * MeV;
      const double kc = std::min(kcut * MeV, e), tc = std::min(tcut * MeV, e);
      const double phot = calc.ComputeCrossSectionPerVolume(e, gm, "phot", mat);
      const double compt = calc.ComputeCrossSectionPerVolume(e, gm, "compt", mat);
      const double conv = calc.ComputeCrossSectionPerVolume(e, gm, "conv", mat);
      const double rayl = calc.ComputeCrossSectionPerVolume(e, gm, "Rayl", mat);
      const double s_res_m = calc.ComputeDEDX(e, em, "eIoni", mat, tc) + calc.ComputeDEDX(e, em, "eBrem", mat, kc);
      const double s_tot_m = calc.ComputeTotalDEDX(e, em, mat);
      const double moller = calc.ComputeCrossSectionPerVolume(e, em, "eIoni", mat, tc);
      const double brem_m = calc.ComputeCrossSectionPerVolume(e, em, "eBrem", mat, kc);
      const double tr_m = calc.GetCrossSectionPerVolume(e, em, "msc", mat);
      const double s_res_p = calc.ComputeDEDX(e, ep, "eIoni", mat, tc) + calc.ComputeDEDX(e, ep, "eBrem", mat, kc);
      const double bhabha = calc.ComputeCrossSectionPerVolume(e, ep, "eIoni", mat, tc);
      const double brem_p = calc.ComputeCrossSectionPerVolume(e, ep, "eBrem", mat, kc);
      const double tr_p = calc.GetCrossSectionPerVolume(e, ep, "msc", mat);
      const double annih = calc.ComputeCrossSectionPerVolume(e, ep, "annihil", mat);
      const double ioni_full = calc.ComputeDEDX(e, em, "eIoni", mat, e);
      const double brem_full = calc.ComputeDEDX(e, em, "eBrem", mat, e);
      constexpr int kBremCuts = 12;
      double bc_e[kBremCuts], bc_p[kBremCuts];
      for (int j = 0; j < kBremCuts; ++j) {
        const double kj = kc * std::pow(std::max(e / kc, 1.0), static_cast<double>(j) / (kBremCuts - 1));
        bc_e[j] = j == kBremCuts - 1 ? 0.0 : calc.ComputeCrossSectionPerVolume(e, em, "eBrem", mat, kj);
        bc_p[j] = j == kBremCuts - 1 ? 0.0 : calc.ComputeCrossSectionPerVolume(e, ep, "eBrem", mat, kj);
      }
      std::cout << e / MeV << " " << phot * mm << " " << compt * mm << " " << conv * mm << " " << rayl * mm << " "
                << s_res_m / (MeV / mm) << " " << s_tot_m / (MeV / mm) << " " << moller * mm << " " << brem_m * mm << " "
                << tr_m * mm << " " << s_res_p / (MeV / mm) << " " << bhabha * mm << " " << brem_p * mm << " "
                << tr_p * mm << " " << annih * mm << " " << ioni_full / (MeV / mm) << " " << brem_full / (MeV / mm);
      for (int j = 0; j < kBremCuts; ++j) std::cout << " " << bc_e[j] * mm;
      for (int j = 0; j < kBremCuts; ++j) std::cout << " " << bc_p[j] * mm;
      {
        const double pt2 = e * (e + 2.0 * CLHEP::electron_mass_c2);
        const double beta2 = pt2 / (pt2 + CLHEP::electron_mass_c2 * CLHEP::electron_mass_c2);
        const int mi = static_cast<int>(mat->GetIndex());
        double scr = 1, q1e = 1, g2e = 1, q1p = 1, g2p = 1;
        mott_e.GetMottCorrectionFactors(std::log(e), beta2, mi, scr, q1e, g2e);
        mott_p.GetMottCorrectionFactors(std::log(e), beta2, mi, scr, q1p, g2p);
        std::cout << " " << q1e << " " << g2e << " " << q1p << " " << g2p;
      }
      std::cout << "\n";
    }
    std::cout << "end\n";
  }
  delete run;
  return 0;
}
