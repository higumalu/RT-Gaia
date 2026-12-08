// GPU 質子引擎的物理資料：阻擋本領、δ 電子、多重散射模型參數、核反應截面，以及核事件庫。
//
// 在 OpenTOPAS 的官方映像裡編譯、執行；物理列表跟參考引擎（g4proton）的全物理一樣（QGSP_<模型>_HP_EMZ），
// 所以 GPU 引擎跟參考引擎的差只會來自輸運演算法，不是資料。
//
// 輸入（stdin）：
//   grid <最低 MeV> <最高 MeV> <點數>          對數能量格子（質子動能；其他粒子用同樣的「每核子 × 質子質量」格子）
//   rangecut <mm>                              產生門檻（同參考引擎的 range cut）：δ 電子門檻 ＝ 它在每個材質換算的能量
//   particles <名稱> ...                       proton deuteron triton He3 alpha
//   physics <BIC|BERT|INCLXX>
//   material <名稱> nist <G4 名稱> [密度] ｜ material <名稱> mix <密度> <n> <符號 分率>... [I <eV>]
//                                              （同 g4proton；mix 的 I 是平均激發能，沒給就照 Geant4 從元素推）
//   events <每點非彈性> <每點彈性> <最低 MeV> <最高 MeV> <點數> <種子>   選配：質子打每個出現的元素
//   output <目錄>
//
// 輸出：
//   tables.txt  每個材質：
//     material <名稱> <密度 g/cm3> <I eV> <電子密度 1/mm3> <元素數> <δ 門檻 MeV>
//     element <Z> <A g/mol> <原子密度 1/mm3> <質量分率>
//     em <粒子> 然後每個能量一列：E  受限阻擋本領  電子阻擋本領（不受限）  核阻擋本領  δ 截面(1/mm)  Tmax   [MeV/mm]
//     had 每個能量一列：E  非彈性(1/mm)  彈性(1/mm)  然後每個元素的「非彈性 彈性」原子截面(mm2)
//     wentzel <Z> 每個能量一列：E  screenZ  kinFactor(mm2)  formfactA  cosTetMaxElec  factB  factD
//     end
//   events_<Z>.bin（有 events 才有）：每筆紀錄 float32 × 6：
//     事件開頭 [−1, 種類(0 非彈性／1 彈性), 能量格, 就地沉積 MeV, 產物數, 0]
//     產物     [代碼, 動能 MeV, 1 − cosθ（對入射方向；小角度也準）, 方位角 φ, A, Z]
//     （同一事件的方位角保留下來：GPU 對整個事件轉同一個隨機角，產物之間的關聯不變，例如 p–p 彈性的反衝）
//     代碼：0 γ、1 e−、2 e+、3 n、4 p、5 d、6 t、7 ³He、8 α、9 更重的核（A、Z）、10 其他、11 入射粒子本身（彈性）
//   events.json 事件庫的能量格與每個元素的筆數
#include <G4Box.hh>
#include <G4DynamicParticle.hh>
#include <G4EmCalculator.hh>
#include <G4EmParameters.hh>
#include <G4Electron.hh>
#include <G4Gamma.hh>
#include <G4HadronicProcess.hh>
#include <G4HadronicProcessStore.hh>
#include <G4LogicalVolume.hh>
#include <G4Material.hh>
#include <G4Neutron.hh>
#include <G4NistManager.hh>
#include <G4PVPlacement.hh>
#include <G4ParticleChange.hh>
#include <G4ParticleGun.hh>
#include <G4ParticleTable.hh>
#include <G4PhysListFactory.hh>
#include <G4ProcessManager.hh>
#include <G4ProcessVector.hh>
#include <G4ProductionCutsTable.hh>
#include <G4Proton.hh>
#include <G4RunManager.hh>
#include <G4Step.hh>
#include <G4StepPoint.hh>
#include <G4SystemOfUnits.hh>
#include <G4TouchableHistory.hh>
#include <G4Track.hh>
#include <G4VUserDetectorConstruction.hh>
#include <G4VUserPrimaryGeneratorAction.hh>
#include <G4WentzelOKandVIxSection.hh>
#include <Randomize.hh>

#include <cmath>
#include <cstdlib>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <sstream>
#include <string>
#include <vector>

namespace {

struct MaterialSpec {
  std::string name, kind, nist;
  double density = -1;
  double mean_ev = -1;
  std::vector<std::pair<std::string, double>> fractions;
};

std::vector<MaterialSpec> gSpecs;
std::vector<G4Material*> gMats;
std::map<int, G4Material*> gTargets;  // 核事件庫的純元素靶（也放進幾何：強子過程要 couple）

void Fail(const std::string& why) {
  std::cerr << "g4ptables: " << why << "\n";
  std::exit(2);
}

// NIST 材質改密度：複製元素組成與 I 值，建一個獨立的材質。不用 G4NistManager::BuildMaterialWithNewDensity —— 它掛著
// 「基礎材質」，追蹤時用基礎材質的表按密度比縮放：G4_LUNG_ICRP 改成 0.26 g/cm³ 時，150 MeV 質子穿過 40 mm 的能量損失
// 少 5%、歧離窄 40%（同組成直接定義 5.72 MeV、原密度等面密度 5.70，基礎材質縮放 5.40）；G4EmCalculator 算的值卻正常
G4Material* WithDensity(const std::string& name, const G4Material* base, double density) {
  const auto* elems = base->GetElementVector();
  const double* frac = base->GetFractionVector();
  auto* m = new G4Material(name, density, static_cast<int>(elems->size()), base->GetState());
  for (size_t k = 0; k < elems->size(); ++k) m->AddElement(const_cast<G4Element*>((*elems)[k]), frac[k]);
  m->GetIonisation()->SetMeanExcitationEnergy(base->GetIonisation()->GetMeanExcitationEnergy());
  return m;
}

class Detector : public G4VUserDetectorConstruction {
 public:
  G4VPhysicalVolume* Construct() override {
    auto nist = G4NistManager::Instance();
    auto world = new G4LogicalVolume(new G4Box("W", 10 * m, 10 * m, 10 * m), nist->FindOrBuildMaterial("G4_Galactic"), "W");
    auto worldPV = new G4PVPlacement(nullptr, {}, world, "W", nullptr, false, 0);
    int i = 0;
    for (const auto& s : gSpecs) {
      G4Material* mat = nullptr;
      if (s.kind == "nist") {
        mat = nist->FindOrBuildMaterial(s.nist);
        if (mat == nullptr) Fail("沒有 NIST 材質 " + s.nist);
        if (s.density > 0 && std::abs(s.density * g / cm3 - mat->GetDensity()) > 1e-9 * g / cm3)
          mat = WithDensity(s.name, mat, s.density * g / cm3);
      } else {
        mat = new G4Material(s.name, s.density * g / cm3, static_cast<int>(s.fractions.size()));
        for (const auto& [sym, w] : s.fractions) mat->AddElement(nist->FindOrBuildElement(sym), w);
        if (s.mean_ev > 0) mat->GetIonisation()->SetMeanExcitationEnergy(s.mean_ev * eV);
      }
      gMats.push_back(mat);
      // 每個材質一個小盒子：G4EmCalculator 要材質真的在幾何裡（才有 couple）
      auto lv = new G4LogicalVolume(new G4Box(s.name, 1 * cm, 1 * cm, 1 * cm), mat, s.name);
      new G4PVPlacement(nullptr, {-9 * m + i * 3 * cm, 0, 0}, lv, s.name, world, false, i);
      ++i;
    }
    for (auto* mat : gMats) {
      for (const auto* el : *mat->GetElementVector()) {
        const int Z = static_cast<int>(el->GetZ());
        if (gTargets.count(Z)) continue;
        auto* t = new G4Material("Z" + std::to_string(Z), 1.0 * g / cm3, 1);
        t->AddElement(nist->FindOrBuildElement(Z), 1);
        gTargets[Z] = t;
        auto lv = new G4LogicalVolume(new G4Box(t->GetName(), 1 * cm, 1 * cm, 1 * cm), t, t->GetName());
        new G4PVPlacement(nullptr, {-9 * m + i * 3 * cm, 0, 0}, lv, t->GetName(), world, false, i);
        ++i;
      }
    }
    return worldPV;
  }
};

class Gun : public G4VUserPrimaryGeneratorAction {
 public:
  Gun() : fGun(new G4ParticleGun(1)) { fGun->SetParticleDefinition(G4Proton::Definition()); }
  ~Gun() override { delete fGun; }
  void GeneratePrimaries(G4Event* e) override { fGun->GeneratePrimaryVertex(e); }

 private:
  G4ParticleGun* fGun;
};

// WentzelVI 的截面參數（protected）拿出來：GPU 用同一個模型的單次散射分佈
class WentzelProbe : public G4WentzelOKandVIxSection {
 public:
  WentzelProbe() : G4WentzelOKandVIxSection(false) {}
  void Probe(const G4Material* mat, int Z, double e, double cut, double out[6]) {
    SetupKinematic(e, mat);
    SetupTarget(Z, cut);
    out[0] = screenZ;
    out[1] = kinFactor / (mm * mm);
    out[2] = formfactA;
    out[3] = cosTetMaxElec;
    out[4] = factB;
    out[5] = factD;
  }
};

std::string IoniProcess(const G4ParticleDefinition* p) {
  auto* pv = p->GetProcessManager()->GetProcessList();
  for (size_t i = 0; i < pv->size(); ++i) {
    const auto& n = (*pv)[i]->GetProcessName();
    if (n.find("Ioni") != std::string::npos) return n;
  }
  return "";
}

bool HasProcess(const G4ParticleDefinition* p, const std::string& name) {
  auto* pv = p->GetProcessManager()->GetProcessList();
  for (size_t i = 0; i < pv->size(); ++i)
    if ((*pv)[i]->GetProcessName() == name) return true;
  return false;
}

int Code(const G4ParticleDefinition* d) {
  const int pdg = d->GetPDGEncoding();
  if (pdg == 22) return 0;
  if (pdg == 11) return 1;
  if (pdg == -11) return 2;
  if (pdg == 2112) return 3;
  if (pdg == 2212) return 4;
  const std::string& n = d->GetParticleName();
  if (n == "deuteron") return 5;
  if (n == "triton") return 6;
  if (n == "He3") return 7;
  if (n == "alpha") return 8;
  if (d->GetBaryonNumber() >= 2 && d->GetPDGCharge() > 0) return 9;
  return 10;
}

}  // namespace

int main() {
  double eLo = 0.01, eHi = 300, rangeCut = 0.05;
  int n = 400;
  std::vector<std::string> particles = {"proton"};
  std::string model = "BIC", output = ".";
  bool events = false;
  int nInel = 0, nEl = 0, nEv = 0;
  double evLo = 1, evHi = 300;
  long seed = 1;
  std::string line;
  while (std::getline(std::cin, line)) {
    std::istringstream s(line);
    std::string key;
    if (!(s >> key) || key[0] == '#') continue;
    if (key == "grid") {
      s >> eLo >> eHi >> n;
    } else if (key == "rangecut") {
      s >> rangeCut;
    } else if (key == "particles") {
      particles.clear();
      std::string p;
      while (s >> p) particles.push_back(p);
      s.clear();
    } else if (key == "physics") {
      s >> model;
    } else if (key == "material") {
      MaterialSpec m;
      s >> m.name >> m.kind;
      if (m.kind == "nist") {
        s >> m.nist;
        if (!(s >> m.density)) {
          m.density = -1;
          s.clear();
        }
      } else if (m.kind == "mix") {
        int k = 0;
        s >> m.density >> k;
        for (int j = 0; j < k; ++j) {
          std::string sym;
          double w = 0;
          s >> sym >> w;
          if (w > 0) m.fractions.emplace_back(sym, w);
        }
        std::string tag;
        if (s >> tag) {
          if (tag != "I" || !(s >> m.mean_ev)) Fail("mix 材質後面只能接 I <eV>：" + line);
        } else {
          s.clear();  // 沒有 I：讀到行尾不是格式錯
        }
      } else {
        Fail("material 的種類要是 nist 或 mix：" + line);
      }
      gSpecs.push_back(m);
    } else if (key == "events") {
      events = true;
      s >> nInel >> nEl >> evLo >> evHi >> nEv >> seed;
    } else if (key == "output") {
      s >> output;
    } else {
      Fail("不認得的輸入：" + line);
    }
    if (s.fail()) Fail("輸入格式錯：" + line);
  }
  if (gSpecs.empty()) Fail("沒有 material");

  CLHEP::HepRandom::setTheSeed(seed);
  auto run = new G4RunManager();
  run->SetUserInitialization(new Detector());
  G4PhysListFactory factory;
  factory.SetVerbose(0);
  auto* phys = factory.GetReferencePhysList("QGSP_" + model + "_HP_EMZ");
  if (phys == nullptr) Fail("沒有物理列表 QGSP_" + model + "_HP_EMZ");
  phys->SetVerboseLevel(0);
  phys->SetDefaultCutValue(rangeCut * mm);
  run->SetUserInitialization(phys);
  run->SetUserAction(new Gun());
  G4EmParameters::Instance()->SetLowestElectronEnergy(1 * keV);
  run->Initialize();
  run->BeamOn(0);

  G4EmCalculator calc;
  auto* store = G4HadronicProcessStore::Instance();
  const auto* proton = G4Proton::Definition();
  auto* ptable = G4ParticleTable::GetParticleTable();
  WentzelProbe wentzel;
  wentzel.Initialise(proton, -1.0);

  std::ofstream out(output + "/tables.txt");
  out.precision(9);
  std::set<int> zs;
  auto* cutsTable = G4ProductionCutsTable::GetProductionCutsTable();
  for (auto& mat : gMats) {
    const auto* elems = mat->GetElementVector();
    // δ 電子門檻：range cut 在這個材質的電子能量（Geant4 最低 990 eV）
    const double cut = cutsTable->ConvertRangeToEnergy(G4Electron::Definition(), mat, rangeCut * mm) / MeV;
    const double* nAt = mat->GetVecNbOfAtomsPerVolume();
    const double* frac = mat->GetFractionVector();
    out << "material " << gSpecs[static_cast<size_t>(&mat - &gMats[0])].name << " " << mat->GetDensity() / (g / cm3) << " "
        << mat->GetIonisation()->GetMeanExcitationEnergy() / eV << " " << mat->GetElectronDensity() * mm3 << " "
        << elems->size() << " " << cut << "\n";
    for (size_t k = 0; k < elems->size(); ++k) {
      const auto* el = (*elems)[k];
      zs.insert(static_cast<int>(el->GetZ()));
      out << "element " << el->GetZ() << " " << el->GetA() / (g / mole) << " " << nAt[k] * mm3 << " " << frac[k] << "\n";
    }
    for (const auto& pname : particles) {
      const auto* p = ptable->FindParticle(pname);
      if (p == nullptr) Fail("沒有粒子 " + pname);
      const std::string ioni = IoniProcess(p);
      if (ioni.empty()) Fail(pname + " 沒有游離過程");
      const bool nuc = HasProcess(p, "nuclearStopping");
      out << "em " << pname << " " << ioni << " " << (nuc ? 1 : 0) << "\n";
      const double ratio = p->GetPDGMass() / proton->GetPDGMass();
      for (int i = 0; i < n; ++i) {
        const double ep = eLo * std::pow(eHi / eLo, static_cast<double>(i) / (n - 1));  // 質子等效動能
        const double e = ep * ratio * MeV;
        const double tau = e / p->GetPDGMass(), rme = CLHEP::electron_mass_c2 / p->GetPDGMass();
        const double tmax = 2.0 * CLHEP::electron_mass_c2 * tau * (tau + 2.0) / (1.0 + 2.0 * rme * (tau + 1.0) + rme * rme);
        const double tc = std::min(cut * MeV, tmax);
        const double sres = calc.ComputeDEDX(e, p, ioni, mat, tc);
        const double sel = calc.ComputeElectronicDEDX(e, p, mat);
        const double snuc = nuc ? calc.ComputeDEDX(e, p, "nuclearStopping", mat) : 0.0;
        const double xdelta = tmax > cut * MeV ? calc.ComputeCrossSectionPerVolume(e, p, ioni, mat, cut * MeV) : 0.0;
        out << e / MeV << " " << sres / (MeV / mm) << " " << sel / (MeV / mm) << " " << snuc / (MeV / mm) << " "
            << xdelta * mm << " " << tmax / MeV << "\n";
      }
    }
    out << "had\n";
    for (int i = 0; i < n; ++i) {
      const double e = eLo * std::pow(eHi / eLo, static_cast<double>(i) / (n - 1)) * MeV;
      out << e / MeV << " " << store->GetInelasticCrossSectionPerVolume(proton, e, mat) * mm << " "
          << store->GetElasticCrossSectionPerVolume(proton, e, mat) * mm;
      for (size_t k = 0; k < elems->size(); ++k) {
        out << " " << store->GetInelasticCrossSectionPerAtom(proton, e, (*elems)[k], mat) / (mm * mm) << " "
            << store->GetElasticCrossSectionPerAtom(proton, e, (*elems)[k], mat) / (mm * mm);
      }
      out << "\n";
    }
    for (size_t k = 0; k < elems->size(); ++k) {
      const int Z = static_cast<int>((*elems)[k]->GetZ());
      out << "wentzel " << Z << "\n";
      for (int i = 0; i < n; ++i) {
        const double e = eLo * std::pow(eHi / eLo, static_cast<double>(i) / (n - 1)) * MeV;
        double v[6];
        wentzel.Probe(mat, Z, e, cut * MeV, v);
        out << e / MeV << " " << v[0] << " " << v[1] << " " << v[2] << " " << v[3] << " " << v[4] << " " << v[5] << "\n";
      }
    }
    out << "end\n";
  }
  out.close();

  if (events) {
    // 質子打每一個元素：直接呼叫物理列表裡的強子過程（同 Geant4 範例 Hadr09 的做法：假的 track／step → PostStepDoIt）
    auto* inel = store->FindProcess(proton, fHadronInelastic);
    auto* elas = store->FindProcess(proton, fHadronElastic);
    if (inel == nullptr || elas == nullptr) Fail("物理列表裡找不到質子的強子過程");
    std::ofstream idx(output + "/events.json");
    idx << "{\"energies\": [";
    for (int i = 0; i < nEv; ++i)
      idx << (i ? ", " : "") << evLo * std::pow(evHi / evLo, static_cast<double>(i) / std::max(nEv - 1, 1));
    idx << "], \"inelastic_per_point\": " << nInel << ", \"elastic_per_point\": " << nEl << ", \"elements\": {";
    bool first = true;
    for (int Z : zs) {
      // 純元素材質：反應的目標核由它決定（同位素照自然豐度）
      auto* target = gTargets.at(Z);
      const G4MaterialCutsCouple* couple = nullptr;
      auto* cuts = G4ProductionCutsTable::GetProductionCutsTable();
      for (size_t c = 0; c < cuts->GetTableSize(); ++c)
        if (cuts->GetMaterialCutsCouple(static_cast<int>(c))->GetMaterial() == target) couple = cuts->GetMaterialCutsCouple(static_cast<int>(c));
      if (couple == nullptr) Fail("純元素靶沒有 couple");
      std::FILE* f = std::fopen((output + "/events_" + std::to_string(Z) + ".bin").c_str(), "wb");
      long records = 0;
      auto write = [&](float a, float b, float c, float d, float e2, float e3) {
        const float rec[6] = {a, b, c, d, e2, e3};
        std::fwrite(rec, sizeof(float), 6, f);
        ++records;
      };
      // 1 − cosθ 與 φ（入射沿 +z）：前向用 (ux² ＋ uy²)／(1 ＋ uz)，避開 1 − uz 的相消
      auto angles = [](const G4ThreeVector& u, float& x, float& phi) {
        const double t = u.x() * u.x() + u.y() * u.y();
        x = static_cast<float>(u.z() > 0 ? t / (1.0 + u.z()) : 1.0 - u.z());
        phi = static_cast<float>(std::atan2(u.y(), u.x()));
      };
      auto* dp = new G4DynamicParticle(proton, G4ThreeVector(0, 0, 1), 1.0);  // track 擁有它
      auto* track = new G4Track(dp, 0.0, G4ThreeVector());
      track->SetTouchableHandle(G4TouchableHandle(new G4TouchableHistory));
      auto* step = new G4Step;
      step->SetTrack(track);
      track->SetStep(step);
      auto* pre = step->GetPreStepPoint();
      auto* post = step->GetPostStepPoint();
      pre->SetPosition(G4ThreeVector());
      post->SetPosition(G4ThreeVector());
      for (int ie = 0; ie < nEv; ++ie) {
        const double e = evLo * std::pow(evHi / evLo, static_cast<double>(ie) / std::max(nEv - 1, 1)) * MeV;
        for (int kind = 0; kind < 2; ++kind) {
          auto* proc = kind == 0 ? inel : elas;
          const int count = kind == 0 ? nInel : nEl;
          for (int ev = 0; ev < count; ++ev) {
            // 同一組 track／step 重複使用（每個事件重設；強子過程的 particle change 會記住 track，刪掉再建會在結束時
            // 弄壞 heap）
            dp->SetKineticEnergy(e);
            dp->SetMomentumDirection(G4ThreeVector(0, 0, 1));
            track->SetKineticEnergy(e);
            track->SetPosition(G4ThreeVector());
            pre->SetKineticEnergy(e);
            pre->SetMomentumDirection(G4ThreeVector(0, 0, 1));
            pre->SetMaterial(target);
            pre->SetMaterialCutsCouple(couple);
            post->SetMaterial(target);
            post->SetMaterialCutsCouple(couple);
            auto* change = static_cast<G4ParticleChange*>(proc->PostStepDoIt(*track, *step));
            const int ns = change->GetNumberOfSecondaries();
            const bool survives = change->GetTrackStatus() == fAlive || change->GetTrackStatus() == fStopButAlive;
            write(-1.0f, static_cast<float>(kind), static_cast<float>(ie),
                  static_cast<float>(change->GetLocalEnergyDeposit() / MeV), static_cast<float>(ns + (survives ? 1 : 0)),
                  0.0f);
            float ax = 0, aphi = 0;
            if (survives) {
              angles(*change->GetMomentumDirection(), ax, aphi);
              write(11.0f, static_cast<float>(change->GetEnergy() / MeV), ax, aphi, 1.0f, 1.0f);
            }
            for (int k = 0; k < ns; ++k) {
              const auto* sec = change->GetSecondary(k);
              const auto* d = sec->GetDefinition();
              angles(sec->GetMomentumDirection(), ax, aphi);
              write(static_cast<float>(Code(d)), static_cast<float>(sec->GetKineticEnergy() / MeV), ax, aphi,
                    static_cast<float>(d->GetBaryonNumber()), static_cast<float>(d->GetPDGCharge() / eplus));
              delete sec;
            }
            change->Clear();
          }
        }
      }
      std::fclose(f);
      idx << (first ? "" : ", ") << "\"" << Z << "\": " << records;
      first = false;
      std::cerr << "events Z=" << Z << " records " << records << "\n";
    }
    idx << "}}\n";
    idx.close();
  }
  // 不拆 run manager：直接呼叫強子過程產生事件之後，Geant4 的解構偶爾會弄壞 heap（Fe、高能非彈性時看到，
  // "corrupted double-linked list"）。輸出都已經寫完關檔；事件的守恆由 Python 端逐筆檢查。
  std::cout.flush();
  std::_Exit(0);
}
