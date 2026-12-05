require("@nomicfoundation/hardhat-ethers");

module.exports = {
  defaultNetwork: "hardhat",
  solidity: "0.8.28",
  paths: {
    cache: "./cache",
    artifacts: "./artifacts"
  },
  networks: {
    // The in-memory local network used by `npm run chain`.
    hardhat: {
      chainId: 31337
    },
    // Lets future project scripts connect to a separately running local node.
    localhost: {
      url: "http://127.0.0.1:8545",
      chainId: 31337
    }
  }
};
